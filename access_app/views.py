import json
import os
import csv
import io
import re
import subprocess
import uuid
import zipfile
from urllib.parse import quote, urlencode
from calendar import monthrange
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from django.shortcuts import render, redirect, get_object_or_404
from django.template.loader import render_to_string
from django.urls import reverse
from django.contrib import messages
from django.db import models, transaction
from django.db.models import Sum, Count
from django.db.models.functions import TruncMonth
from django.utils import timezone
from django.utils import timezone
from django.http import JsonResponse, HttpResponse
from django.conf import settings
from django.views.decorators.csrf import csrf_exempt
from functools import wraps
from .models import Database, Capital, Expense, T1Summary, ClientBalance, FromSource, TransferType, OfficeName, InternalTransfer, DeliveryArea, SystemUser, ImportAlert, BalanceType, CurrencyCapital, OrderType, Message, SystemSetting, Dbcash, WhatsAppMessage, WhatsAppQRState
from .forms import DatabaseForm, CapitalForm, CapitalDepositForm, ExpenseForm, InternalTransferForm


# --- Cross-platform helpers (Windows local / Linux server) ---
_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _kill_process(pid):
    """Kill a process (and its children) cross-platform."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        else:
            import signal
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    except Exception:
        pass
from .whatsapp_parser import parse_whatsapp_text
import openpyxl
from urllib.parse import quote

BACKUP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backups")

WA_TZ = ZoneInfo("Africa/Tripoli")


def _libya_now():
    """Return the current Libya time as a naive datetime for legacy fields."""
    return datetime.now(WA_TZ).replace(tzinfo=None)


def _libya_today():
    return _libya_now().date()


def _bot_dir():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "whatsapp-bot")


def _wa_ts_to_naive(ts):
    try:
        t = float(ts)
        if t > 1e12:
            t = t / 1000.0
        if t <= 0:
            raise ValueError
        return datetime.fromtimestamp(t, WA_TZ).replace(tzinfo=None)
    except Exception:
        return timezone.now()


def _naive_to_unix(dt):
    try:
        return int(dt.replace(tzinfo=WA_TZ).timestamp())
    except Exception:
        return 0


def _as_bool(value, default=True):
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _normalize_group_jid(jid):
    jid = (jid or "").strip()
    if not jid:
        return ""
    if "@g.us" in jid:
        return jid.split("@g.us")[0] + "@g.us"
    if jid.endswith("@id") or jid.endswith("@lid"):
        return jid.rsplit("@", 1)[0] + "@g.us"
    return jid


def _wa_is_duplicate(wamsg_id, sender, jid, text):
    if wamsg_id:
        return WhatsAppMessage.objects.filter(wamsg_id=wamsg_id).exists()
    return WhatsAppMessage.objects.filter(
        wamsg_id="", sender=sender, group_jid=jid, message_text=text
    ).exists()


_WA_POST_RE = re.compile(r"بر[يی]د|بوس[طت][ةه]?|تسليم\s*يد(?:وي)?|يد(?:اً|ا)?\s*ب\s*يد|post|📮|📬|📭|📪|📫|📯|📝", re.IGNORECASE)


def _wa_is_post(text, ttype=""):
    """هل الحوالة عبر البريد؟ (البريد/البوسطة/رمز بريدي أو نوع التحويل) — تأخذ سعر البريد الأدنى."""
    return bool(_WA_POST_RE.search(text or "") or _WA_POST_RE.search(ttype or ""))


def _wa_pick_rate(rate, post_rate, text, ttype=""):
    if post_rate is not None and _wa_is_post(text, ttype):
        return post_rate
    return rate


def _wa_extract_post_rate(text, rate):
    """يستخرج سعر البريد من نص إعلان فيه سعران (مثل: فودافون 5.45 · بريد 5.40)."""
    if not text or not _wa_is_post(text):
        return None
    candidates = []
    for a, b in re.findall(r"(?<!\d)(\d{1,2})\s*[.,،]\s*(\d{1,2})(?!\d)", text):
        try:
            val = float(f"{a}.{b}")
        except ValueError:
            continue
        if 1 <= val <= 100 and (rate is None or abs(val - rate) > 1e-9):
            candidates.append(val)
    if candidates:
        return min(candidates) if rate is not None else candidates[-1]
    return rate


_WA_GENERAL_RE = re.compile(r"فودافون|انستا|أنستا|كاش|insta|vodafone|محفظة|بنك", re.IGNORECASE)
_WA_USD_RE = re.compile(r"دولار", re.IGNORECASE)


def _wa_rate_timeline():
    """أحداث تغيير السعر في جميع المجموعات المراقبة: (التوقيت، السعر العام، سعر البريد، العملة).
    إعلان البريد فقط يحدّث سعر البريد دون المساس بالسعر العام."""
    st = SystemSetting.get()
    monitored_jids = []
    if st.monitored_group_jid:
        monitored_jids.append(st.monitored_group_jid)
    for j in (st.monitored_group_jids or "").split(","):
        j = j.strip()
        if j:
            monitored_jids.append(j)
    
    # إذا لم تُضبط مجموعات في الإعدادات، استنتجها من الرسائل التي فيها أسعار (بوسترات)
    if not monitored_jids:
        # خذ المجموعات التي فيها رسائل بسعر بلا مبلغ (بوسترات)
        inferred_jids = list(WhatsAppMessage.objects.filter(
            amount__isnull=True,
            exchange_rate__isnull=False,
            exchange_rate__gte=1,
        ).values_list("group_jid", flat=True).distinct())
        if inferred_jids:
            monitored_jids = inferred_jids
        else:
            monitored_jids = [WA_ZAJEL_GROUP]
    
    rows = WhatsAppMessage.objects.filter(
        group_jid__in=monitored_jids,
        amount__isnull=True,
        exchange_rate__isnull=False,
        exchange_rate__gte=1,
    ).order_by("timestamp", "id").values_list("timestamp", "exchange_rate", "post_rate", "currency", "message_text")
    events = []
    last_general = {}
    for ts, rate, post_rate, currency, text in rows:
        text = text or ""
        if _WA_USD_RE.search(text):
            continue
        cur = (currency or "").strip() or "ج م"
        post_only = _wa_is_post(text) and not _WA_GENERAL_RE.search(text)
        if post_only:
            general = last_general.get(cur, rate)
            post = rate if post_rate is None else post_rate
        else:
            general = rate
            post = post_rate
        last_general[cur] = general
        events.append((ts, general, post, cur))
    return events


def _wa_rate_event_at(ts, timeline=None, currency=None):
    if ts is None:
        return None, None
    if timeline is None:
        timeline = _wa_rate_timeline()
    want = (currency or "").strip() or "ج م"
    def _cur(c):
        return (c or "").strip() or "ج م"
    best = None
    for ets, rate, post_rate, cur in timeline:
        if _cur(cur) != want:
            continue
        if ets <= ts:
            best = (rate, post_rate)
        else:
            break
    if best is not None:
        return best
    day = ts.date() if hasattr(ts, "date") else ts
    for ets, rate, post_rate, cur in timeline:
        if _cur(cur) == want and ets.date() == day:
            return rate, post_rate
    return None, None


def _wa_rate_at(ts, timeline=None, currency=None):
    """آخر سعر عام معلن قبل/عند لحظة ts — يُطبّق على كل الحوالات حتى يتغيّر السعر.
    وإن كانت قبل أول إعلان في يومها فتأخذ أول إعلان ذلك اليوم."""
    return _wa_rate_event_at(ts, timeline, currency)[0]


def _write_sync_request(payload):
    path = os.path.join(_bot_dir(), "sync_request")
    stale = os.path.join(_bot_dir(), "sync_result")
    if os.path.exists(stale):
        try:
            os.remove(stale)
        except OSError:
            pass
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    return path


def _consume_sync_result():
    path = os.path.join(_bot_dir(), "sync_result")
    if not os.path.exists(path):
        return None
    data = None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        pass
    try:
        os.remove(path)
    except Exception:
        pass
    return data


def _sync_result_message(result):
    """يحوّل نتيجة السحب إلى (مستوى, نص) لعرضها كرسالة أو JSON."""
    if result.get("ok"):
        if str(result.get("mode", "")).startswith("history"):
            return "success", (
                f"وصلت مزامنة تاريخ واتساب: وُجد {result.get('found', 0)} | "
                f"جديد {result.get('saved', 0)} | مكرر {result.get('duplicates', 0)}"
            )
        if result.get("mode") == "catchup":
            return "success", (
                result.get("note")
                or "تمت إعادة اتصال الواتساب — الرسائل الفائتة تصل تلقائيًا خلال ثوانٍ"
            )
        if result.get("mode") == "gapfill":
            if not result.get("found"):
                return "success", "السحب العكسي الذكي: لا توجد رسائل أحدث غير محفوظة — سجلك محدّث"
            return "success", (
                f"السحب العكسي الذكي اكتمل: وُجد {result.get('found', 0)} | "
                f"جديد {result.get('saved', 0)} | مكرر {result.get('duplicates', 0)} — "
                "توقف عند أول رسالة محفوظة مسبقاً"
            )
        return "success", (
            f"اكتمل السحب: وُجد {result.get('found', 0)} | جديد {result.get('saved', 0)} | "
            f"مكرر {result.get('duplicates', 0)} | جولات {result.get('rounds', 0)}"
        )
    err = result.get("error", "خطأ غير معروف")
    if any(k in err for k in ("لا يوجد رد", "انتهت مهلة", "لم يرد")):
        err += " | جرّب تفعيل مزامنة التاريخ الكامل ثم أعد ربط الواتساب"
    return "error", f"فشل السحب: {err}"


def _ensure_backup_dir():
    os.makedirs(BACKUP_DIR, exist_ok=True)


def _backup_transactions(label="auto"):
    _ensure_backup_dir()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"transactions_{label}_{timestamp}.csv"
    filepath = os.path.join(BACKUP_DIR, filename)
    qs = Database.objects.all().order_by("id")
    if not qs.exists():
        return None
    field_names = [f.name for f in Database._meta.get_fields() if hasattr(f, 'column')]
    with open(filepath, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow(field_names)
        for obj in qs:
            writer.writerow([getattr(obj, fn, '') for fn in field_names])
    return filename


def _backup_capital(label="auto"):
    _ensure_backup_dir()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"capital_{label}_{timestamp}.csv"
    filepath = os.path.join(BACKUP_DIR, filename)
    qs = Capital.objects.all().order_by("id")
    if not qs.exists():
        return None
    field_names = [f.name for f in Capital._meta.get_fields() if hasattr(f, 'column')]
    with open(filepath, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow(field_names)
        for obj in qs:
            writer.writerow([getattr(obj, fn, '') for fn in field_names])
    return filename


def _backup_all(label="manual"):
    _ensure_backup_dir()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"full_backup_{label}_{timestamp}.csv"
    filepath = os.path.join(BACKUP_DIR, filename)

    all_models = [
        ("Database", Database),
        ("Capital", Capital),
        ("ClientBalance", ClientBalance),
        ("Expense", Expense),
        ("InternalTransfer", InternalTransfer),
        ("BalanceType", BalanceType),
        ("CurrencyCapital", CurrencyCapital),
        ("OfficeName", OfficeName),
        ("OrderType", OrderType),
        ("TransferType", TransferType),
        ("FromSource", FromSource),
        ("DeliveryArea", DeliveryArea),
        ("SystemUser", SystemUser),
        ("Message", Message),
        ("ImportAlert", ImportAlert),
        ("SystemSetting", SystemSetting),
        ("T1Summary", T1Summary),
        ("Dbcash", Dbcash),
    ]

    with open(filepath, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow(["TABLE", "ID", "DATA"])
        for model_name, model in all_models:
            for obj in model.objects.all():
                data = {}
                for field in model._meta.get_fields():
                    if hasattr(field, 'column'):
                        val = getattr(obj, field.name, '')
                        if hasattr(val, 'isoformat'):
                            val = val.isoformat()
                        elif hasattr(val, 'pk'):
                            val = val.pk if val else ''
                        data[field.name] = val
                # File/Image fields and a few legacy values are not directly
                # JSON serializable.  Store their textual representation so
                # one such field cannot break the complete online backup.
                writer.writerow([model_name, obj.pk, json.dumps(data, ensure_ascii=False, default=str)])
    return filename


def _restore_transactions(filepath):
    with open(filepath, 'r', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        count = 0
        for row in reader:
            data = {}
            for k, v in row.items():
                if k == 'id':
                    continue
                if k in ('date', 'time'):
                    try:
                        data[k] = datetime.strptime(v, "%Y-%m-%d").date() if k == 'date' else datetime.strptime(v, "%H:%M:%S").time() if v else None
                    except (ValueError, TypeError):
                        data[k] = None
                elif k in ('transfer_amount', 'transfered_amount', 'exchange_rate'):
                    try:
                        data[k] = float(v) if v else 0
                    except ValueError:
                        data[k] = 0
                else:
                    data[k] = v if v else ''
            try:
                Database.objects.create(**data)
                count += 1
            except Exception:
                pass
        return count


def _restore_capital(filepath):
    with open(filepath, 'r', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        count = 0
        for row in reader:
            data = {}
            for k, v in row.items():
                if k == 'id':
                    continue
                if k in ('date', 'time'):
                    try:
                        data[k] = datetime.strptime(v, "%Y-%m-%d").date() if k == 'date' else datetime.strptime(v, "%H:%M:%S").time() if v else None
                    except (ValueError, TypeError):
                        data[k] = None
                elif k in ('cash_in', 'cash_out', 'libyan_cash', 'libyan_withdraw', 'exchange_rate'):
                    try:
                        data[k] = float(v) if v else 0
                    except ValueError:
                        data[k] = 0
                else:
                    data[k] = v if v else ''
            try:
                Capital.objects.create(**data)
                count += 1
            except Exception:
                pass
        return count


def _restore_all(filepath):
    model_map = {
        "Database": Database,
        "Capital": Capital,
        "ClientBalance": ClientBalance,
        "Expense": Expense,
        "InternalTransfer": InternalTransfer,
        "BalanceType": BalanceType,
        "CurrencyCapital": CurrencyCapital,
        "OfficeName": OfficeName,
        "OrderType": OrderType,
        "TransferType": TransferType,
        "FromSource": FromSource,
        "DeliveryArea": DeliveryArea,
        "SystemUser": SystemUser,
        "Message": Message,
        "ImportAlert": ImportAlert,
        "SystemSetting": SystemSetting,
        "T1Summary": T1Summary,
        "Dbcash": Dbcash,
    }

    float_fields_map = {
        "Database": ('transfer_amount', 'transfered_amount', 'exchange_rate'),
        "Capital": ('cash_in', 'cash_out', 'libyan_cash', 'libyan_withdraw', 'exchange_rate'),
        "ClientBalance": ('egp_balance', 'lyd_balance'),
        "Expense": ('amount',),
        "InternalTransfer": ('amount',),
        "T1Summary": ('amount',),
        "Dbcash": ('amount',),
    }

    date_fields = ('date', 'time', 'last_updated', 'created_at')

    with open(filepath, 'r', encoding='utf-8-sig') as f:
        reader = csv.reader(f)
        next(reader, None)
        count = 0
        for row in reader:
            if len(row) < 3:
                continue
            table_name = row[0]
            model = model_map.get(table_name)
            if not model:
                continue
            try:
                data = json.loads(row[2])
            except Exception:
                continue
            for k in list(data.keys()):
                if k == 'id':
                    del data[k]
                    continue
                v = data[k]
                if k in date_fields:
                    if v and isinstance(v, str):
                        try:
                            data[k] = datetime.fromisoformat(v).date() if 'date' in k else datetime.fromisoformat(v).time() if k == 'time' else datetime.fromisoformat(v)
                        except (ValueError, TypeError):
                            data[k] = None
                    else:
                        data[k] = None
                elif k in float_fields_map.get(table_name, ()):
                    try:
                        data[k] = float(v) if v else 0
                    except (ValueError, TypeError):
                        data[k] = 0
                elif k.endswith('_id'):
                    try:
                        data[k] = int(v) if v else None
                    except (ValueError, TypeError):
                        data[k] = None
            try:
                model.objects.create(**data)
                count += 1
            except Exception:
                pass
        return count


def login_view(request):
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        setting = SystemSetting.get()
        # During maintenance, only the dedicated maintenance account is allowed
        # to sign in; normal user passwords are temporarily rejected.
        if setting.maintenance_mode:
            if username != "main":
                messages.error(request, "وضع الصيانة مفعل. استخدم حساب main وكلمة مرور الصيانة.")
                return render(request, "login.html")
            user = SystemUser.objects.filter(username="main", is_active=True).first()
            if not user or not user.check_password(password):
                messages.error(request, "كلمة مرور وضع الصيانة غير صحيحة")
                return render(request, "login.html")
            request.session["user_id"] = user.id
            request.session["username"] = user.username
            request.session["is_admin"] = True
            return redirect("welcome")
        if username == "main":
            messages.error(request, "حساب main يعمل فقط أثناء وضع الصيانة")
            return render(request, "login.html")
        user = SystemUser.objects.filter(username=username).first()
        if user and user.check_password(password):
            if not user.is_active:
                messages.error(request, "تم تعطيل هذا الحساب. تواصل مع المدير.")
                return render(request, "login.html")
            request.session["user_id"] = user.id
            request.session["username"] = user.username
            request.session["is_admin"] = user.is_admin
            return redirect("welcome")
        messages.error(request, "اسم المستخدم أو كلمة المرور غير صحيحة")
    return render(request, "login.html")


def welcome_view(request):
    if "user_id" not in request.session:
        return redirect("login")
    return render(request, "welcome.html", {
        "username": request.session.get("username", ""),
        "is_admin": request.session.get("is_admin", False),
    })


def logout_view(request):
    request.session.flush()
    return redirect("login")


def login_required_custom(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if "user_id" not in request.session:
            return redirect("login")
        return view_func(request, *args, **kwargs)
    return wrapper


def get_current_user(request):
    user_id = request.session.get("user_id")
    if user_id:
        return SystemUser.objects.filter(id=user_id).first()
    return None


def has_perm(request, perm_name):
    user = get_current_user(request)
    if user:
        return user.has_perm(perm_name)
    return False


def _get_clients_with_remaining():
    clients_qs = ClientBalance.objects.all().order_by("name")
    clients = []
    total_egp = 0
    for c in clients_qs:
        # ClientBalance is the source of truth for the current balance. It
        # includes opening/manual amounts that are not represented by a
        # Capital deposit row, so the ticker and dashboard use the same value.
        remaining = c.egp_balance or 0
        c.remaining_egp = remaining
        total_egp += remaining
        clients.append(c)
    return clients, total_egp


@login_required_custom
def home(request):
    db_count = Database.objects.count()
    # Carryover rows represent an already existing balance, not a new
    # deposit.  Excluding them keeps the dashboard totals consistent with
    # the per-client balance calculation in _get_clients_with_remaining().
    capital_qs = Capital.objects.exclude(in_type="ترحيل")
    cap_count = capital_qs.count()
    exp_count = Expense.objects.count()
    client_count = ClientBalance.objects.count()

    agg = Database.objects.aggregate(
        total_lyd=Sum("transfer_amount"),
        total_egp=Sum("transfered_amount"),
    )
    db_total_lyd = agg["total_lyd"] or 0
    db_total_egp = agg["total_egp"] or 0
    avg_rate = round(db_total_egp / db_total_lyd, 3) if db_total_lyd else 0

    cap_agg = capital_qs.aggregate(
        total_egp=Sum("cash_in"),
        total_lyd=Sum("libyan_cash"),
    )
    cap_total_egp = cap_agg["total_egp"] or 0
    cap_total_lyd = cap_agg["total_lyd"] or 0
    cap_avg_rate = round(cap_total_egp / cap_total_lyd, 3) if cap_total_lyd else 0

    exp_agg = Expense.objects.aggregate(total=Sum("amount"))
    exp_total = exp_agg["total"] or 0

    clients, total_egp_clients = _get_clients_with_remaining()
    # The headline net balance must include every recorded transfer,
    # including manually entered transfers whose sender is not linked to a
    # ClientBalance record.  The client breakdown remains available below.
    remaining_egp = total_egp_clients
    coverage_rate = round((db_total_egp / cap_total_egp) * 100, 1) if cap_total_egp else 0
    coverage_rate = min(coverage_rate, 100)

    month_names = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
                   "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
    monthly_financial = []
    for month_number, month_name in enumerate(month_names, 1):
        tx_month = Database.objects.filter(date__year=datetime.now().year, date__month=month_number)
        cap_month = Capital.objects.filter(date__year=datetime.now().year, date__month=month_number).exclude(in_type="ترحيل")
        month_db_egp = float(tx_month.aggregate(t=Sum("transfered_amount"))["t"] or 0)
        month_db_lyd = float(tx_month.aggregate(t=Sum("transfer_amount"))["t"] or 0)
        month_cap_egp = float(cap_month.aggregate(t=Sum("cash_in"))["t"] or 0)
        month_cap_lyd = float(cap_month.aggregate(t=Sum("libyan_cash"))["t"] or 0)
        month_rate = round(month_cap_egp / month_cap_lyd, 3) if month_cap_lyd else 0
        month_egp_surplus = month_cap_egp - month_db_egp
        month_lyd_surplus = month_cap_lyd - month_db_lyd
        month_profit = (month_egp_surplus / month_rate - month_lyd_surplus) if month_rate else 0
        monthly_financial.append({
            "month": month_name,
            "deposits": round(month_cap_egp, 2),
            "transfers": round(month_db_egp, 2),
            "rate": month_rate,
            "profit": round(month_profit, 2),
        })
    active_months = [item for item in monthly_financial if item["deposits"] or item["transfers"]]
    best_month = max(active_months, key=lambda item: item["profit"]) if active_months else {"month": "-", "profit": 0, "transfers": 0, "rate": 0}
    worst_month = min(active_months, key=lambda item: item["profit"]) if active_months else {"month": "-", "profit": 0}
    avg_active_transfers = sum(item["transfers"] for item in active_months) / len(active_months) if active_months else 0
    avg_active_rate = sum(item["rate"] for item in active_months if item["rate"]) / len([item for item in active_months if item["rate"]]) if any(item["rate"] for item in active_months) else 0
    driver_bits = []
    if best_month.get("transfers", 0) > avg_active_transfers * 1.1:
        driver_bits.append("ارتفاع حجم التحويلات")
    if avg_active_rate and best_month.get("rate", 0) < avg_active_rate * 0.98:
        driver_bits.append("انخفاض متوسط سعر الصرف")
    profit_driver = " و ".join(driver_bits) if driver_bits else "توازن حجم التحويلات مع سعر الصرف"

    # Profit chart: daily for the last seven days by default, with optional
    # day-to-day, month, or full-year filtering from the dashboard.
    profit_from_raw = request.GET.get("profit_from", "").strip()
    profit_to_raw = request.GET.get("profit_to", "").strip()
    profit_year_raw = request.GET.get("profit_year", "").strip()
    profit_month_raw = request.GET.get("profit_month", "").strip()
    today_date = _libya_today()
    chart_mode = "daily"
    try:
        profit_from = datetime.strptime(profit_from_raw, "%Y-%m-%d").date() if profit_from_raw else None
        profit_to = datetime.strptime(profit_to_raw, "%Y-%m-%d").date() if profit_to_raw else None
    except ValueError:
        profit_from, profit_to = None, None
    try:
        filter_year = int(profit_year_raw) if profit_year_raw else today_date.year
        filter_month = int(profit_month_raw) if profit_month_raw else 0
    except ValueError:
        filter_year, filter_month = today_date.year, 0

    if profit_from_raw or profit_to_raw:
        profit_from = profit_from or profit_to or today_date
        profit_to = profit_to or profit_from
        if profit_from > profit_to:
            profit_from, profit_to = profit_to, profit_from
        chart_title = f"الربح اليومي من {profit_from} إلى {profit_to}"
    elif filter_month:
        profit_from = datetime(filter_year, filter_month, 1).date()
        if filter_month == 12:
            profit_to = datetime(filter_year + 1, 1, 1).date() - timedelta(days=1)
        else:
            profit_to = datetime(filter_year, filter_month + 1, 1).date() - timedelta(days=1)
        chart_title = f"الربح اليومي لشهر {month_names[filter_month - 1]} {filter_year}"
    elif profit_year_raw:
        chart_mode = "monthly"
        chart_title = f"حركة الأرباح الشهرية لعام {filter_year}"
    else:
        profit_from, profit_to = today_date - timedelta(days=6), today_date
        chart_title = "الربح اليومي — آخر 7 أيام"

    if chart_mode == "monthly":
        profit_chart_data = monthly_financial
    else:
        profit_chart_data = []
        cursor = profit_from
        while cursor <= profit_to:
            tx_day = Database.objects.filter(date=cursor)
            cap_day = Capital.objects.filter(date=cursor).exclude(in_type="ترحيل")
            day_db_egp = float(tx_day.aggregate(t=Sum("transfered_amount"))["t"] or 0)
            day_db_lyd = float(tx_day.aggregate(t=Sum("transfer_amount"))["t"] or 0)
            day_cap_egp = float(cap_day.aggregate(t=Sum("cash_in"))["t"] or 0)
            day_cap_lyd = float(cap_day.aggregate(t=Sum("libyan_cash"))["t"] or 0)
            day_rate = round(day_cap_egp / day_cap_lyd, 3) if day_cap_lyd else 0
            day_profit = (((day_cap_egp - day_db_egp) / day_rate) - (day_cap_lyd - day_db_lyd)) if day_rate else 0
            profit_chart_data.append({
                "month": cursor.strftime("%d/%m"),
                "deposits": round(day_cap_egp, 2),
                "transfers": round(day_db_egp, 2),
                "rate": day_rate,
                "profit": round(day_profit, 2),
            })
            cursor += timedelta(days=1)
    chart_profit_total = round(sum(item["profit"] for item in profit_chart_data), 2)
    chart_profit_average = round(chart_profit_total / len(profit_chart_data), 2) if profit_chart_data else 0
    peak_profit_day = max(profit_chart_data, key=lambda item: item["profit"]) if profit_chart_data else {"month": "-", "profit": 0}
    loss_profit_day = min(profit_chart_data, key=lambda item: item["profit"]) if profit_chart_data else {"month": "-", "profit": 0}

    latest = list(Database.objects.order_by("-date")[:10])
    latest_capital = list(Capital.objects.select_related("client", "from_source").order_by("-date")[:10])

    return render(request, "home.html", {
        "db_count": db_count,
        "cap_count": cap_count,
        "exp_count": exp_count,
        "client_count": client_count,
        "db_total_lyd": db_total_lyd,
        "db_total_egp": db_total_egp,
        "avg_rate": avg_rate,
        "cap_total_egp": cap_total_egp,
        "cap_total_lyd": cap_total_lyd,
        "cap_avg_rate": cap_avg_rate,
        "remaining_egp": remaining_egp,
        "coverage_rate": coverage_rate,
        "monthly_financial": monthly_financial,
        "best_month": best_month,
        "worst_month": worst_month,
        "profit_driver": profit_driver,
        "profit_chart_data": profit_chart_data,
        "profit_chart_title": chart_title,
        "chart_profit_total": chart_profit_total,
        "chart_profit_average": chart_profit_average,
        "peak_profit_day": peak_profit_day,
        "loss_profit_day": loss_profit_day,
        "profit_from": profit_from_raw,
        "profit_to": profit_to_raw,
        "profit_year": profit_year_raw,
        "profit_month": profit_month_raw,
        "latest": latest,
        "latest_capital": latest_capital,
        "clients": clients,
        "total_egp_clients": total_egp_clients,
        "exp_total": exp_total,
        "today": _libya_now(),
    })


def transactions(request):
    order = request.GET.get("order", "desc")
    order_field = "-seq" if order == "desc" else "seq"
    qs = Database.objects.select_related("from_source", "office_name", "order_type", "transfer_type").all().order_by(order_field)
    q = request.GET.get("q", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    year = request.GET.get("year", "").strip()
    month_from = request.GET.get("month_from", "").strip()
    month_to = request.GET.get("month_to", "").strip()
    office_id = request.GET.get("office", "").strip()
    if year or month_from or month_to:
        date_from = date_to = ""
    elif not date_from and not date_to:
        date_from = date_to = _libya_today().isoformat()

    if q:
        qs = qs.filter(
            models.Q(sender_name__icontains=q) |
            models.Q(receiver_name__icontains=q) |
            models.Q(order_number__icontains=q) |
            models.Q(receiver_tele__icontains=q) |
            models.Q(sender_tele__icontains=q) |
            models.Q(transfer_amount__icontains=q) |
            models.Q(exchange_rate__icontains=q) |
            models.Q(remarks__icontains=q)
        )
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    if year:
        qs = qs.filter(date__year=year)
    if month_from:
        qs = qs.filter(date__month__gte=month_from)
    if month_to:
        qs = qs.filter(date__month__lte=month_to)

    if office_id:
        qs = qs.filter(office_name_id=office_id)

    amount_filter = request.GET.get("amount", "").strip()
    if amount_filter:
        try:
            amount_val = float(amount_filter.replace(",", ""))
            qs = qs.filter(transfered_amount=amount_val)
        except ValueError:
            pass

    agg = qs.aggregate(
        total_egp=Sum("transfered_amount"),
        total_lyd=Sum("transfer_amount"),
    )

    total_egp_val = agg["total_egp"] or 0
    total_lyd_val = agg["total_lyd"] or 0
    avg_rate = round(total_egp_val / total_lyd_val, 3) if total_lyd_val else 0
    filtered_count = qs.count()
    total_count = Database.objects.count()

    clients, total_egp_clients = _get_clients_with_remaining()

    is_filtered = bool(q or date_from or date_to or year or month_from or month_to or amount_filter or office_id)

    return render(request, "transactions_list.html", {
        "title": "الحوالات",
        "transactions": qs,
        "q": q,
        "date_from": date_from,
        "date_to": date_to,
        "selected_year": year,
        "selected_month_from": month_from,
        "selected_month_to": month_to,
        "selected_office": office_id,
        "offices": OfficeName.objects.all().order_by("office_name"),
        "show_office": True,
        "total_egp": total_egp_val,
        "total_lyd": total_lyd_val,
        "avg_rate": avg_rate,
        "clients": clients,
        "total_egp_clients": total_egp_clients,
        "order": order,
        "filtered_count": filtered_count,
        "total_count": total_count,
        "is_filtered": is_filtered,
        "amount_filter": amount_filter,
    })


@login_required_custom
def office_transfers_report(request):
    """Show transfer totals grouped by office for the selected period."""
    today = datetime.now().date()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    year = request.GET.get("year", "").strip()
    month_from = request.GET.get("month_from", "").strip()
    month_to = request.GET.get("month_to", "").strip()

    if year or month_from or month_to:
        date_from = date_to = ""
    elif not date_from and not date_to:
        date_from = date_to = _libya_today().isoformat()
    q = request.GET.get("q", "").strip()
    amount_filter = request.GET.get("amount", "").strip()
    office_id = request.GET.get("office", "").strip()
    if year or month_from or month_to:
        date_from = date_to = ""
    elif not any((date_from, date_to)):
        date_from = date_to = today.isoformat()

    display_date_from, display_date_to = date_from, date_to
    if year or month_from or month_to:
        display_year = int(year or today.year)
        display_month_from = int(month_from or 1)
        display_month_to = int(month_to or 12)
        display_date_from = datetime(display_year, display_month_from, 1).date().isoformat()
        display_date_to = datetime(display_year, display_month_to, monthrange(display_year, display_month_to)[1]).date().isoformat()

    qs = Database.objects.select_related("office_name", "transfer_type").all()
    if date_from: qs = qs.filter(date__gte=date_from)
    if date_to: qs = qs.filter(date__lte=date_to)
    if year: qs = qs.filter(date__year=year)
    if month_from: qs = qs.filter(date__month__gte=month_from)
    if month_to: qs = qs.filter(date__month__lte=month_to)
    if q:
        qs = qs.filter(models.Q(sender_name__icontains=q) | models.Q(receiver_name__icontains=q) | models.Q(order_number__icontains=q) | models.Q(receiver_tele__icontains=q) | models.Q(remarks__icontains=q))
    if office_id: qs = qs.filter(office_name_id=office_id)
    if amount_filter:
        try: qs = qs.filter(transfered_amount=float(amount_filter.replace(",", "")))
        except ValueError: pass

    groups = {}
    for transfer in qs.order_by("office_name__office_name", "date", "id"):
        name = transfer.office_name.office_name if transfer.office_name else "العربي"
        group = groups.setdefault(name, {"name": name, "rows": [], "egp": 0, "lyd": 0})
        group["rows"].append(transfer)
        group["egp"] += transfer.transfered_amount or 0
        group["lyd"] += transfer.transfer_amount or 0
    return render(request, "office_transfers_report.html", {
        "groups": list(groups.values()), "date_from": display_date_from, "date_to": display_date_to,
        "total_count": sum(len(g["rows"]) for g in groups.values()),
        "total_egp": sum(g["egp"] for g in groups.values()), "total_lyd": sum(g["lyd"] for g in groups.values()),
    })


def _reverse_transaction_balance(obj):
    if "أحمد ياسين" in (obj.sender_name or ""):
        egp = obj.transfered_amount or 0
        lyd = obj.transfer_amount or 0
        if egp > 0:
            ahmed = ClientBalance.objects.filter(name__contains="أحمد ياسين").first()
            if ahmed:
                ahmed.egp_balance += egp
                ahmed.lyd_balance -= lyd
                ahmed.save()


def _reverse_capital_balance(obj):
    client = obj.client
    egp = obj.cash_in or 0
    lyd = obj.libyan_cash or 0
    if client and egp > 0:
        client.egp_balance -= egp
        client.lyd_balance -= lyd
        client.save()


def delete_transaction(request, id):
    obj = get_object_or_404(Database, id=id)
    _reverse_transaction_balance(obj)
    obj.delete()
    messages.success(request, f"✅ تم حذف العملية #{id} واستعادة الرصيد.")
    return redirect("transactions")


def delete_capital(request, id):
    obj = get_object_or_404(Capital, id=id)
    _reverse_capital_balance(obj)
    obj.delete()
    name = obj.client.name if obj.client else "-"
    messages.success(request, f"✅ تم حذف رصيد #{id} من {name} وتحديث الرصيد.")
    return redirect("capital_list")


def bulk_delete_transactions(request):
    if request.method == "POST":
        ids = request.POST.getlist("ids")
        count = 0
        for obj in Database.objects.filter(id__in=ids):
            _reverse_transaction_balance(obj)
            obj.delete()
            count += 1
        messages.success(request, f"✅ تم حذف {count} عملية واستعادة الأرصدة.")
    return redirect("transactions")


def bulk_delete_capital(request):
    if request.method == "POST":
        ids = request.POST.getlist("ids")
        count = 0
        for obj in Capital.objects.filter(id__in=ids):
            _reverse_capital_balance(obj)
            obj.delete()
            count += 1
        messages.success(request, f"✅ تم حذف {count} رصيد وتحديث الأرصدة.")
    return redirect("capital_list")


def clear_all_transactions(request):
    from django.db import transaction
    backup_file = _backup_transactions("before_clear")
    with transaction.atomic():
        ids = list(Database.objects.values_list("id", flat=True))
        for obj in Database.objects.filter(id__in=ids):
            _reverse_transaction_balance(obj)
        count = len(ids)
        Database.objects.filter(id__in=ids).delete()
    msg = f"✅ تم مسح {count} حوالة بالكامل واستعادة جميع الأرصدة."
    if backup_file:
        msg += f" (النسخة الاحتياطية: {backup_file})"
    messages.success(request, msg)
    return redirect("transactions")


def clear_all_capital(request):
    from django.db import transaction
    backup_file = _backup_capital("before_clear")
    with transaction.atomic():
        ids = list(Capital.objects.values_list("id", flat=True))
        for obj in Capital.objects.filter(id__in=ids):
            _reverse_capital_balance(obj)
        count = len(ids)
        Capital.objects.filter(id__in=ids).delete()
    msg = f"✅ تم مسح {count} رصيد بالكامل وتحديث الأرصدة."
    if backup_file:
        msg += f" (النسخة الاحتياطية: {backup_file})"
    messages.success(request, msg)
    return redirect("capital_list")


def capital_list(request):
    order = request.GET.get("order", "desc")
    order_field = "-id" if order == "desc" else "id"
    qs = Capital.objects.select_related("client", "from_source").all().order_by(order_field)
    q = request.GET.get("q", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    client_id = request.GET.get("client", "").strip()
    year = request.GET.get("year", "").strip()
    month_from = request.GET.get("month_from", "").strip()
    month_to = request.GET.get("month_to", "").strip()

    if year or month_from or month_to:
        date_from = date_to = ""
    elif not date_from and not date_to:
        date_from = date_to = _libya_today().isoformat()

    if q:
        qs = qs.filter(
            models.Q(cash_in__icontains=q) |
            models.Q(libyan_cash__icontains=q) |
            models.Q(exchange_rate__icontains=q) |
            models.Q(remarks__icontains=q) |
            models.Q(client__name__icontains=q) |
            models.Q(from_source__from_field__icontains=q)
        )
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    if client_id:
        qs = qs.filter(client_id=client_id)
    if year:
        qs = qs.filter(date__year=year)
    if month_from:
        qs = qs.filter(date__month__gte=month_from)
    if month_to:
        qs = qs.filter(date__month__lte=month_to)

    agg = qs.aggregate(
        total_egp=Sum("cash_in"),
        total_lyd=Sum("libyan_cash"),
    )

    total_egp_val = agg["total_egp"] or 0
    total_lyd_val = agg["total_lyd"] or 0
    avg_rate = round(total_egp_val / total_lyd_val, 3) if total_lyd_val else 0
    filtered_count = qs.count()
    total_count = Capital.objects.count()

    clients = ClientBalance.objects.all().order_by("name")

    is_filtered = bool(q or date_from or date_to or client_id or year or month_from or month_to)

    return render(request, "capital_list.html", {
        "title": "الأرصدة",
        "capitals": qs,
        "clients": clients,
        "q": q,
        "date_from": date_from,
        "date_to": date_to,
        "selected_client": client_id,
        "selected_year": year,
        "selected_month_from": month_from,
        "selected_month_to": month_to,
        "total_egp": total_egp_val,
        "total_lyd": total_lyd_val,
        "avg_rate": avg_rate,
        "order": order,
        "filtered_count": filtered_count,
        "total_count": total_count,
        "is_filtered": is_filtered,
    })


def expenses_list(request):
    from datetime import datetime as dt
    qs = Expense.objects.all().order_by("-date")
    q = request.GET.get("q", "").strip()
    expense_type = request.GET.get("expense_type", "").strip()
    paid_by = request.GET.get("paid_by", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    date_from_month = request.GET.get("date_from_month", "").strip()
    date_to_month = request.GET.get("date_to_month", "").strip()
    amount_from = request.GET.get("amount_from", "").strip()
    amount_to = request.GET.get("amount_to", "").strip()

    if date_from_month:
        try:
            y, m = date_from_month.split("-")
            date_from = f"{y}-{m}-01"
        except:
            pass
    if date_to_month:
        try:
            y, m = date_to_month.split("-")
            import calendar
            last_day = calendar.monthrange(int(y), int(m))[1]
            date_to = f"{y}-{m}-{last_day}"
        except:
            pass

    if q:
        qs = qs.filter(
            models.Q(expense_type__icontains=q) |
            models.Q(notes__icontains=q) |
            models.Q(paid_by__icontains=q)
        )
    if expense_type:
        qs = qs.filter(expense_type__icontains=expense_type)
    if paid_by:
        qs = qs.filter(paid_by__icontains=paid_by)
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    if amount_from:
        qs = qs.filter(amount__gte=amount_from)
    if amount_to:
        qs = qs.filter(amount__lte=amount_to)

    expense_types = Expense.objects.values_list("expense_type", flat=True).distinct().order_by("expense_type")
    paid_by_list = Expense.objects.values_list("paid_by", flat=True).distinct().order_by("paid_by")
    total = qs.aggregate(t=Sum("amount"))["t"] or 0
    return render(request, "expenses_list.html", {
        "title": "المصروفات",
        "expenses": qs[:500],
        "q": q,
        "expense_filter": expense_type,
        "paid_by_filter": paid_by,
        "date_from": date_from,
        "date_to": date_to,
        "date_from_month": date_from_month,
        "date_to_month": date_to_month,
        "amount_from": amount_from,
        "amount_to": amount_to,
        "expense_types": expense_types,
        "paid_by_list": paid_by_list,
        "total": total,
    })


def add_expense(request):
    if request.method == "POST":
        form = ExpenseForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "✅ تم إضافة المصروف بنجاح.")
            return redirect("expenses_list")
    else:
        form = ExpenseForm(initial={"date": datetime.now().strftime("%Y-%m-%d")})
    expense_types = Expense.objects.values_list("expense_type", flat=True).distinct().order_by("expense_type")
    paid_by_list = Expense.objects.values_list("paid_by", flat=True).distinct().order_by("paid_by")
    return render(request, "add_expense.html", {
        "title": "إضافة مصروف",
        "form": form,
        "expense_types": expense_types,
        "paid_by_list": paid_by_list,
    })


def edit_expense(request, id):
    obj = get_object_or_404(Expense, id=id)
    if request.method == "POST":
        form = ExpenseForm(request.POST, instance=obj)
        if form.is_valid():
            form.save()
            messages.success(request, "✅ تم تعديل المصروف بنجاح.")
            return redirect("expenses_list")
    else:
        form = ExpenseForm(instance=obj)
    expense_types = Expense.objects.values_list("expense_type", flat=True).distinct().order_by("expense_type")
    paid_by_list = Expense.objects.values_list("paid_by", flat=True).distinct().order_by("paid_by")
    return render(request, "add_expense.html", {
        "title": "تعديل مصروف",
        "form": form,
        "edit_mode": True,
        "expense_types": expense_types,
        "paid_by_list": paid_by_list,
    })


def delete_expense(request, id):
    obj = get_object_or_404(Expense, id=id)
    obj.delete()
    messages.success(request, f"✅ تم حذف المصروف #{id}.")
    return redirect("expenses_list")


def clear_all_expenses(request):
    count = Expense.objects.count()
    Expense.objects.all().delete()
    messages.success(request, f"✅ تم مسح {count} مصروف بالكامل.")
    return redirect("expenses_list")


def _import_excel(model_class, file, field_map, request):
    wb = openpyxl.load_workbook(file, read_only=True)
    ws = wb.active
    rows_iter = iter(ws.iter_rows(values_only=True))
    header = [str(c).strip() if c else "" for c in next(rows_iter, [])]
    col_index = {h: i for i, h in enumerate(header)}
    created = 0
    errors = []
    for row_idx, row in enumerate(rows_iter, start=2):
        kwargs = {}
        for excel_col, model_field in field_map.items():
            idx = col_index.get(excel_col)
            if idx is not None and idx < len(row):
                kwargs[model_field] = row[idx]
        try:
            model_class.objects.create(**kwargs)
            created += 1
        except Exception as e:
            errors.append(f"الصف {row_idx}: {e}")
    wb.close()
    if created:
        messages.success(request, f"تم استيراد {created} سجل بنجاح.")
    for err in errors:
        messages.error(request, err)


def _next_order_number(office_code=""):
    from django.db.models import Max
    from django.db.models.functions import Cast
    from django.db.models import Value, IntegerField
    today = datetime.now().strftime("%Y%m%d")
    prefix = f"خ-{today}-{office_code}-" if office_code else f"خ-{today}-"
    last = Database.objects.filter(
        order_number__startswith=prefix
    ).annotate(
        num=Cast("order_number", IntegerField())
    ).aggregate(Max("num"))["num__max"]
    if last:
        return str(last + 1)
    return f"{prefix}001"


def _insert_seq_near(anchor, mode):
    if mode == "before":
        prev = Database.objects.filter(seq__lt=anchor.seq).order_by("-seq").first()
        if prev:
            return (prev.seq + anchor.seq) / 2
        return anchor.seq - 1 or -1
    nxt = Database.objects.filter(seq__gt=anchor.seq).order_by("seq").first()
    if nxt:
        return (anchor.seq + nxt.seq) / 2
    return anchor.seq + 1


def add_transaction(request):
    now_str = datetime.now().strftime("%Y-%m-%d")
    time_str = datetime.now().strftime("%H:%M")
    next_num = _next_order_number()
    insert_anchor = None
    insert_mode = ""
    for key in ("before", "after"):
        ref_id = request.GET.get(key) or request.POST.get(key)
        if ref_id:
            insert_anchor = Database.objects.filter(id=ref_id).first()
            if insert_anchor:
                insert_mode = key
                break
    initial = {"order_number": next_num, "office_name": 1, "date": now_str, "time": time_str}
    if insert_anchor:
        if insert_anchor.date:
            initial["date"] = insert_anchor.date.strftime("%Y-%m-%d")
        if insert_anchor.time:
            initial["time"] = insert_anchor.time.strftime("%H:%M")
    form = DatabaseForm(initial=initial)

    clients, total_egp = _get_clients_with_remaining()
    offices = OfficeName.objects.all()
    if request.method == "POST":
        if "excel_file" in request.FILES:
            field_map = {
                "sender_name": "sender_name",
                "receiver_name": "receiver_name",
                "transfer_amount": "transfer_amount",
                "exchange_rate": "exchange_rate",
                "order_number": "order_number",
                "date": "date",
                "time": "time",
                "sender_tele": "sender_tele",
                "receiver_tele": "receiver_tele",
                "receiver_region": "receiver_region",
                "transfered_amount": "transfered_amount",
                "remarks": "remarks",
            }
            _import_excel(Database, request.FILES["excel_file"], field_map, request)
            return redirect("transactions")
        post_data = request.POST.copy()
        client_id = post_data.get("from_source", "")
        if not client_id:
            messages.error(request, "❌ يجب اختيار 'من رصيد' قبل الحفظ.")
            form = DatabaseForm(post_data)
            return render(request, "form.html", {
                "title": "إضافة حوالة جديدة",
                "form": form,
                "submit_label": "حفظ الحوالة",
                "clients": clients,
                "total_egp": total_egp,
                "offices": offices,
                "insert_anchor": insert_anchor,
                "insert_mode": insert_mode,
            })
        client_name = ClientBalance.objects.filter(id=client_id).values_list("name", flat=True).first()
        if client_name:
            from_obj, _ = FromSource.objects.get_or_create(from_field=client_name)
            post_data["from_source"] = from_obj.id
        office_id = post_data.get("office_name", "")
        if office_id:
            office = OfficeName.objects.filter(id=office_id).first()
            if office:
                post_data["order_number"] = _next_order_number(office.code)
        form = DatabaseForm(post_data)
        if form.is_valid():
            t = form.save(commit=False)
            if insert_anchor:
                t.seq = _insert_seq_near(insert_anchor, insert_mode)
            t.save()
            return render(request, "transaction_success.html", {"t": t})
    return render(request, "form.html", {
        "title": "إضافة حوالة جديدة",
        "form": form,
        "submit_label": "حفظ الحوالة",
        "clients": clients,
        "total_egp": total_egp,
        "offices": offices,
        "insert_anchor": insert_anchor,
        "insert_mode": insert_mode,
    })


def import_whatsapp(request):
    results = []
    raw_text = ""
    use_prev_rate = request.POST.get("use_prev_rate") or request.GET.get("use_prev_rate")
    import_date_str = request.POST.get("import_date", "")
    import_date = None
    if import_date_str:
        try:
            import_date = datetime.strptime(import_date_str, "%Y-%m-%d")
        except ValueError:
            import_date = None
    if request.method == "POST":
        use_prev_rate = request.POST.get("use_prev_rate")
        if "text_file" in request.FILES:
            raw_text = request.FILES["text_file"].read().decode("utf-8-sig")
        elif "pasted_text" in request.POST:
            raw_text = request.POST["pasted_text"]
        elif "raw_text" in request.POST:
            raw_text = request.POST["raw_text"]

        if "filtered_results" in request.POST and request.POST["filtered_results"]:
            try:
                parsed = json.loads(request.POST["filtered_results"])
            except (json.JSONDecodeError, ValueError):
                parsed = []
        elif raw_text:
            parsed = parse_whatsapp_text(raw_text)
            if use_prev_rate and parsed:
                last_rate = None
                for item in parsed:
                    if item.get("exchange_rate"):
                        last_rate = item["exchange_rate"]
                    elif last_rate:
                        item["exchange_rate"] = last_rate
                        if item.get("amount_egp") and last_rate > 0:
                            item["amount_lyd"] = round(item["amount_egp"] / last_rate, 2)
        else:
            parsed = []

        if raw_text and not parsed:
            messages.error(request, "لم يتم التعرف على أي حوالة صالحة. تأكد من تنسيق النص.")
        else:
            if "confirm" in request.POST:
                missing_types = [item for item in parsed if not str(item.get("transfer_type") or "").strip()]
                if missing_types:
                    messages.error(request, f"⚠️ توجد {len(missing_types)} حوالة بدون نوع تحويل. حدّد النوع في الاستيراد الذكي قبل الإدخال.")
                    if request.POST.get("return_to") == "smart_import":
                        return redirect("smart_import")
                    return redirect("import_whatsapp")
                sender_client_id = request.POST.get("client_id")
                if sender_client_id:
                    ahmed = ClientBalance.objects.filter(id=sender_client_id).first()
                else:
                    ahmed = ClientBalance.objects.filter(name__contains="أحمد ياسين").first()
                from_whatsapp, _ = FromSource.objects.get_or_create(from_field="واتساب")
                created = 0
                errors = []
                created_records = []
                order_num_str = _next_order_number()
                order_num_parts = order_num_str.rsplit("-", 1)
                order_num_seq = int(order_num_parts[-1]) if len(order_num_parts) > 1 else 1
                order_num_prefix = "-".join(order_num_parts[:-1]) + "-" if len(order_num_parts) > 1 else order_num_str
                for item in parsed:
                    try:
                        amount_lyd = item["amount_lyd"]
                        amount_egp = item["amount_egp"]
                        if ahmed:
                            ahmed.egp_balance -= amount_egp
                            ahmed.lyd_balance += amount_lyd
                            ahmed.save()

                        tt_name = str(item.get("transfer_type") or "").strip()
                        tt, _ = TransferType.objects.get_or_create(Transfer_type=tt_name)
                        office_label = str(item.get("office_name") or "").strip()
                        office_obj = None
                        if office_label and not item.get("office_unrecognized"):
                            office_obj, _ = OfficeName.objects.get_or_create(office_name=office_label)
                        rec = Database.objects.create(
                            sender_name="أحمد ياسين",
                            receiver_tele=item.get("receiver_tele") or "",
                            transfer_amount=amount_lyd,
                            exchange_rate=item["exchange_rate"],
                            transfered_amount=amount_egp,
                            transfer_type=tt,
                            order_number=f"{order_num_prefix}{order_num_seq:03d}",
                            date=import_date or _libya_now(),
                            time=_libya_now(),
                            from_source=from_whatsapp,
                            office_name=office_obj,
                        )
                        created_records.append(rec)
                        created += 1
                        order_num_seq += 1
                    except Exception as e:
                        errors.append(f"خطأ: {e}")

                if created:
                    client_label = ahmed.name if ahmed else "أحمد ياسين"
                    word = "حوالة" if created == 1 else "حوالات"
                    messages.success(request, f"✅ تم استيراد {created} {word} بنجاح وخصمها من رصيد {client_label}.")
                if not created and not errors:
                    messages.warning(request, "⚠️ لم يتم استيراد أي حوالة. تأكد من صحة البيانات.")
                if errors:
                    ImportAlert.objects.create(
                        import_type="whatsapp",
                        total_items=len(parsed),
                        success_count=created,
                        failed_count=len(errors),
                        failed_details="\n".join(errors),
                    )
                    messages.error(request, f"❌ فشل استيراد {len(errors)} من {len(parsed)} حوالة. السبب: {errors[0]}")
                    if len(errors) > 1:
                        messages.info(request, f"📋 تفاصيل الفشل ({len(errors)} رسالة):")
                        for i, err in enumerate(errors[:5], 1):
                            messages.warning(request, f"  {i}. {err}")
                        if len(errors) > 5:
                            messages.info(request, f"  ... و {len(errors) - 5} أخطاء أخرى. راجع تنبيهات الاستيراد.")
                if request.POST.get("return_to") == "smart_import":
                    return redirect("smart_import")
                return render(request, "import_whatsapp.html", {
                    "title": "استيراد حوالات خارجية",
                    "created_records": created_records,
                    "db_count": Database.objects.count(),
                    "db_total_egp": Database.objects.aggregate(t=Sum("transfered_amount"))["t"] or 0,
                    "use_prev_rate": use_prev_rate,
                    "whatsapp_alerts": ImportAlert.objects.filter(import_type="whatsapp")[:10],
                    "today": _libya_today(),
                })
            else:
                results = parsed

    whatsapp_alerts = ImportAlert.objects.filter(import_type="whatsapp")[:10]
    return render(request, "import_whatsapp.html", {
        "title": "استيراد حوالات خارجية",
        "results": results,
        "raw_text": raw_text,
        "db_count": Database.objects.count(),
        "db_total_egp": Database.objects.aggregate(t=Sum("transfered_amount"))["t"] or 0,
        "use_prev_rate": use_prev_rate,
        "whatsapp_alerts": whatsapp_alerts,
        "today": _libya_today(),
    })


def add_capital(request):
    form = CapitalDepositForm(initial={"date": datetime.now().strftime("%Y-%m-%d")})
    if request.method == "POST":
        form = CapitalDepositForm(request.POST)
        if form.is_valid():
            client = form.cleaned_data["client"]
            amount_egp = form.cleaned_data["amount_egp"]
            exchange_rate = form.cleaned_data["exchange_rate"]
            amount_lyd = round(amount_egp / exchange_rate, 2) if exchange_rate else 0
            date = form.cleaned_data["date"]
            notes = form.cleaned_data.get("notes", "")

            client.egp_balance += amount_egp
            client.lyd_balance += amount_lyd
            client.save()

            Capital.objects.create(
                cash_in=amount_egp,
                libyan_cash=amount_lyd,
                date=date,
                in_type="إيداع",
                exchange_rate=exchange_rate,
                remarks=notes,
                client=client,
            )

            messages.success(request, f"✅ تم إيداع {amount_egp:,.2f} EGP لحساب {client.name} (مايعادل {amount_lyd:,.2f} LYD)")
            return redirect("capital_list")
    return render(request, "deposit_form.html", {
        "title": "إضافة رصيد",
        "form": form,
        "submit_label": "إيداع الرصيد",
        "back_url": "capital_list",
    })


import re
from datetime import datetime as dt


def _ar_to_western(s):
    """Convert Arabic-Indic digits (٠١٢٣٤٥٦٧٨٩) to Western digits."""
    return s.translate(str.maketrans('٠١٢٣٤٥٦٧٨٩', '0123456789'))


def _is_skip_line(ln):
    """Return True if line should be skipped (phone, timestamp, noise)."""
    clean = ln.replace(" ", "").replace("-", "").replace("+", "").replace("(", "").replace(")", "")
    # Phone numbers: 10+ digits
    if re.match(r'^[\d\s\-\+\(\)]+$', clean) and len(clean) >= 10:
        return True
    # Time patterns: "3:31", "14:30", "3:31 ص", "3:31 م"
    if re.match(r'^\d{1,2}:\d{2}(\s*[صمم])?$', ln.replace(" ", "")):
        return True
    # Lines that are just dates
    if re.match(r'^\d{1,2}[/-]\d{1,2}[/-]\d{2,4}$', ln.replace(" ", "")):
        return True
    return False


def _clean_number(raw):
    """Clean a number string: handle dot as thousands separator (500.000 = 500000)."""
    # WhatsApp Arabic exports commonly use the Arabic comma in amounts such
    # as ``179،000``.  It is a thousands separator here, not a decimal point.
    raw = raw.strip().rstrip(".").replace("،", ",")
    # If pattern is like 500.000 (3 digits after dot) -> dot is thousands separator
    if re.match(r'^\d{1,3}\.\d{3}$', raw):
        return float(raw.replace(".", ""))
    # Otherwise remove dots that are thousands separators (e.g., 1.000.000)
    parts = raw.split(".")
    if len(parts) > 2:
        return float("".join(parts))
    # Normal: replace comma with nothing, keep dot as decimal
    return float(raw.replace(",", ""))


def _extract_egp(ln):
    """Try to extract EGP amount from a single line. Returns float or None.
    Returns None if the number has 🇾🇪🇱🇾 flag (meaning it's LYD, not EGP)."""
    # If line has 🇾🇪 or 🇱🇾 flag after number AND has 'ج.م' or 'ج م', it's EGP not LYD
    # Otherwise 🇾🇪 just means "via Yemen channel", not currency - ignore it

    # Pattern 1: "استلام XXX" or "دخول XXX" - extract the EGP amount.
    # WhatsApp messages sometimes put quotation marks between the label and
    # amount: استلام " 1500 ج.م
    m = re.search(r'(?:استلام|دخول)\s*["«»“”]??\s*(\d[\d,\.،]*)', ln)
    if m:
        try:
            v = _clean_number(m.group(1))
            if re.search(r'(?:ألف|الف)', ln) and v < 10000:
                v *= 1000
            elif re.search(r'مليون', ln) and v < 10000:
                v *= 1000000
            if v >= 10:
                return v
        except ValueError:
            pass

    # Pattern 2: "القيمة:XXX" or "القيمة XXX"
    m = re.search(r'القيمو?ه?ة?[:\s]*(\d[\d,\.،]*)', ln)
    if m:
        try:
            v = _clean_number(m.group(1))
            if v >= 10:
                return v
        except ValueError:
            pass

    # Pattern 3: "XXX جنيه مصري" or "XXXج.م" or "XXX ج م"
    m = re.search(r'(\d[\d,\.،]*)\s*ج[.\s]*م', ln)
    if m:
        try:
            v = _clean_number(m.group(1))
            if v >= 10:
                return v
        except ValueError:
            pass

    # Pattern 4: "XXXالف" or "XXX الف"
    m = re.search(r'(\d[\d,\.،]*)\s*(?:ألف|الف)', ln)
    if m:
        try:
            v = _clean_number(m.group(1)) * 1000
            if v >= 10:
                return v
        except ValueError:
            pass

    # Pattern 5: "XXXمليون" or "XXX مليون"
    m = re.search(r'(\d[\d,\.،]*)\s*مليون', ln)
    if m:
        try:
            v = _clean_number(m.group(1)) * 1000000
            if v >= 10:
                return v
        except ValueError:
            pass

    # Pattern 6: "حول له XXX"
    m = re.search(r'حول\s+له?\s+(\d[\d,\.،]*)', ln)
    if m:
        try:
            v = _clean_number(m.group(1))
            if v >= 10:
                return v
        except ValueError:
            pass

    # Pattern 7: bare number on its own line (e.g., "296000")
    m = re.match(r'^\s*(\d[\d,\.،]*)\s*$', ln)
    if m:
        try:
            v = _clean_number(m.group(1))
            if v >= 50:
                return v
        except ValueError:
            pass

    return None


def _extract_rate(ln):
    """Try to extract exchange rate from a single line. Returns float or None."""
    # Strip flag emojis and normalize Arabic comma before matching
    ln_clean = re.sub(r'[\U0001f1e6-\U0001f1ff]{2}', '', ln).strip()
    ln_clean = ln_clean.replace("،", ".")

    # Pattern 1: "سعر X" or "سعر: X"
    m = re.search(r'سعر[:\s]*(\d[\d,\.]*)', ln_clean)
    if m:
        r_str = m.group(1).replace(",", ".")
        try:
            v = float(r_str)
            if 3 < v < 10:
                return v
        except ValueError:
            pass

    # Pattern 2: "X♻️"
    m = re.search(r'(\d+[\.,]?\d*)\s*♻', ln_clean)
    if m:
        r_str = m.group(1).replace(",", ".")
        try:
            v = float(r_str)
            if 3 < v < 10:
                return v
        except ValueError:
            pass

    # Pattern 3: standalone rate number (when سعر is on separate line)
    m = re.match(r'^\s*(\d+[\.,]?\d*)\s*$', ln_clean)
    if m:
        r_str = m.group(1).replace(",", ".")
        try:
            v = float(r_str)
            if 3 < v < 10:
                return v
        except ValueError:
            pass

    return None


def parse_balance_lines(text):
    """Parse WhatsApp balance messages. Extracts EGP amount and rate from each block.
    
    Format: each message has 'استلام XXX' (EGP amount) and 'سعر X' (rate).
    Numbers may have attached letters like '400الف' (=400,000) or '76200🇾🇪' (=LYD).
    """
    text = _ar_to_western(text)

    # Split into blocks using WhatsApp timestamp patterns
    # Format 1: [12/07, 11:59 pm]  Format 2: [11:59 pm, 12/07/2026]
    blocks = re.split(r'\[?\d{1,2}[/-]\d{1,2},?\s*\d{1,2}:\d{2}(?:\s*(?:am|pm|ص|م))?\]?\s*|\[?\d{1,2}:\d{2}\s*(?:am|pm|ص|م)\s*,\s*\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\]?\s*', text, flags=re.IGNORECASE)

    # Pasted messages are sometimes copied without WhatsApp timestamps. In
    # that format each receipt starts with "استلام"; split those receipts so
    # a whole pasted batch is not reduced to its first balance only.
    if len(blocks) == 1:
        starts = list(re.finditer(r'(?m)^\s*استلام\b', text))
        if len(starts) > 1:
            blocks = [text[m.start():starts[i + 1].start() if i + 1 < len(starts) else None]
                      for i, m in enumerate(starts)]

    results = []
    for block in blocks:
        block = block.strip()
        if not block or len(block) < 5:
            continue

        lines = block.split('\n')
        egp = None
        rate = None
        found_istalam = False

        for li, line in enumerate(lines):
            ln = line.strip()
            if not ln:
                continue

            # Extract EGP from 'استلام' line
            if egp is None:
                egp = _extract_egp(ln)
                if egp is None and 'استلام' in ln:
                    found_istalam = True
                elif egp is not None:
                    found_istalam = False

            # If استلام found but no number on same line, check next line
            if egp is None and found_istalam and li + 1 < len(lines):
                next_ln = lines[li + 1].strip()
                if next_ln:
                    egp = _extract_egp(next_ln)
                    if egp is not None:
                        found_istalam = False

            # Extract rate from 'سعر' line or standalone number
            if rate is None:
                rate = _extract_rate(ln)

            # Check for bare number with 🇾🇪 flag - treat as EGP (not LYD)
            if egp is None:
                m = re.search(r'(\d[\d,\.]*)\s*🇾🇪', ln)
                if m:
                    try:
                        v = _clean_number(m.group(1))
                        if v >= 10:
                            egp = v
                    except ValueError:
                        pass

        if egp is None or rate is None:
            continue

        # Sanity check - skip nonsensical results
        if egp < 10:
            continue

        final_lyd = round(egp / rate, 2) if rate else 0

        results.append({
            "egp": egp,
            "rate": rate,
            "lyd": final_lyd,
        })

    return results


def import_balance(request):
    from django.shortcuts import get_object_or_404
    clients = ClientBalance.objects.all().order_by("name")
    results = []
    raw_text = ""
    selected_client_id = None
    selected_date = None
    if request.method == "POST":
        if "text_file" in request.FILES:
            raw_text = request.FILES["text_file"].read().decode("utf-8-sig")
        elif "pasted_text" in request.POST:
            raw_text = request.POST["pasted_text"]
        elif "raw_text" in request.POST:
            raw_text = request.POST["raw_text"]
        selected_client_id = request.POST.get("client_id")
        selected_date_str = request.POST.get("import_date", "").strip()
        selected_date = dt.strptime(selected_date_str, "%Y-%m-%d").date() if selected_date_str else None
        has_filtered = "filtered_results" in request.POST and request.POST.get("filtered_results")
        if has_filtered or (raw_text and selected_client_id):
            client_name = ClientBalance.objects.filter(id=selected_client_id).values_list("name", flat=True).first()
            if "filtered_results" in request.POST and request.POST["filtered_results"]:
                try:
                    parsed = json.loads(request.POST["filtered_results"])
                except (json.JSONDecodeError, ValueError):
                    parsed = []
            else:
                parsed = parse_balance_lines(raw_text)
            if not parsed:
                messages.error(request, "لم يتم التعرف على أي بيانات صالحة.")
            else:
                for item in parsed:
                    item["client_name"] = client_name or "-"
                    if not isinstance(item.get("date"), (type(None),)):
                        try:
                            if isinstance(item["date"], str):
                                item["date"] = dt.strptime(item["date"], "%Y-%m-%d").date()
                        except (ValueError, TypeError):
                            item["date"] = selected_date or _libya_today()
                    else:
                        item["date"] = selected_date or _libya_today()
                if "confirm" in request.POST:
                    client = get_object_or_404(ClientBalance, id=selected_client_id)
                    created = 0
                    errors = []
                    created_records = []
                    for item in parsed:
                        try:
                            # Accept preview data from older clients as well as the
                            # current format (egp/rate/lyd).
                            egp = float(item.get("egp", item.get("amount_egp", item.get("cash_in", 0))) or 0)
                            rate = float(item.get("rate", item.get("exchange_rate", 0)) or 0)
                            lyd = float(item.get("lyd", item.get("amount_lyd", item.get("libyan_cash", 0))) or 0)
                            if egp <= 0 or rate <= 0:
                                raise ValueError("المبلغ أو سعر الصرف غير صالح")
                            if lyd <= 0:
                                lyd = round(egp / rate, 2)
                            client.egp_balance = (client.egp_balance or 0) + egp
                            client.lyd_balance = (client.lyd_balance or 0) + lyd
                            rec = Capital.objects.create(
                                cash_in=egp,
                                libyan_cash=lyd,
                                exchange_rate=rate,
                                date=item["date"],
                                in_type="إيداع",
                                client=client,
                            )
                            created_records.append(rec)
                            created += 1
                        except Exception as e:
                            errors.append(f"خطأ في سطر: EGP={item.get('egp', '?')}, السعر={item.get('rate', '?')} - {e}")
                    client.save()
                    if created:
                        messages.success(request, f"✅ تم استيراد {created} رصيد لحساب {client.name}.")
                    if not created and not errors:
                        messages.warning(request, "⚠️ لم يتم استيراد أي رصيد. تأكد من صحة البيانات.")
                    if errors:
                        ImportAlert.objects.create(
                            import_type="balance",
                            total_items=len(parsed),
                            success_count=created,
                            failed_count=len(errors),
                            failed_details="\n".join(errors),
                        )
                        messages.error(request, f"❌ فشل استيراد {len(errors)} من {len(parsed)} رصيد. السبب: {errors[0]}")
                        if len(errors) > 1:
                            messages.info(request, f"📋 تفاصيل الفشل ({len(errors)} سطر):")
                            for i, err in enumerate(errors[:5], 1):
                                messages.warning(request, f"  {i}. {err}")
                            if len(errors) > 5:
                                messages.info(request, f"  ... و {len(errors) - 5} أخطاء أخرى. راجع تنبيهات الاستيراد.")
                    if request.POST.get("return_to") == "smart_import":
                        return redirect("smart_import")
                    return render(request, "import_balance.html", {
                        "title": "استيراد أرصدة خارجية",
                        "clients": clients,
                        "created_records": created_records,
                        "selected_client_id": selected_client_id,
                        "selected_date": selected_date,
                        "cap_count": Capital.objects.count(),
                        "cap_total_egp": Capital.objects.aggregate(t=Sum("cash_in"))["t"] or 0,
                        "balance_alerts": ImportAlert.objects.filter(import_type="balance")[:10],
                        "today": _libya_today(),
                    })
                else:
                    results = parsed
    balance_alerts = ImportAlert.objects.filter(import_type="balance")[:10]
    return render(request, "import_balance.html", {
        "title": "استيراد أرصدة خارجية",
        "clients": clients,
        "results": results,
        "raw_text": raw_text,
        "selected_client_id": selected_client_id,
        "selected_date": selected_date,
        "cap_count": Capital.objects.count(),
        "cap_total_egp": Capital.objects.aggregate(t=Sum("cash_in"))["t"] or 0,
        "balance_alerts": balance_alerts,
        "today": _libya_today(),
    })


def _export_period_label(request):
    """Return a filesystem/browser-safe period label for exported reports."""
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    if date_from and date_to:
        if date_from > date_to:
            date_from, date_to = date_to, date_from
        return date_from if date_from == date_to else f"{date_from}_الى_{date_to}"
    return date_from or date_to or datetime.now().strftime("%Y-%m-%d")


def export_transfers_excel(request):
    q = request.GET.get("q", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    year = request.GET.get("year", "").strip()
    month_from = request.GET.get("month_from", "").strip()
    month_to = request.GET.get("month_to", "").strip()
    office_id = request.GET.get("office", "").strip()
    amount = request.GET.get("amount", "").strip()
    rows = Database.objects.select_related("transfer_type", "office_name").order_by("-date", "-id")
    if q:
        rows = rows.filter(models.Q(sender_name__icontains=q) | models.Q(receiver_name__icontains=q) | models.Q(order_number__icontains=q) | models.Q(receiver_tele__icontains=q) | models.Q(sender_tele__icontains=q) | models.Q(remarks__icontains=q))
    if date_from: rows = rows.filter(date__gte=date_from)
    if date_to: rows = rows.filter(date__lte=date_to)
    if year: rows = rows.filter(date__year=year)
    if month_from: rows = rows.filter(date__month__gte=month_from)
    if month_to: rows = rows.filter(date__month__lte=month_to)
    if office_id: rows = rows.filter(office_name_id=office_id)
    if amount:
        try: rows = rows.filter(transfered_amount=float(amount.replace(",", "")))
        except ValueError: pass
    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    filename = f"تقرير-الحوالات-{_export_period_label(request)}.xlsx"
    response["Content-Disposition"] = f"attachment; filename=transfers.xlsx; filename*=UTF-8''{quote(filename)}"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "الحوالات"
    show_office = bool(office_id)
    headers = ["رقم الطلب", "التاريخ", "الوقت", "المرسل", "هاتف المرسل", "المستلم", "هاتف المستلم", "المبلغ مصري", "سعر الصرف", "المبلغ ليبي", "نوع التحويل"]
    if show_office:
        headers.append("المكتب")
    headers.extend(["منطقة المستلم", "ملاحظات"])
    header_font = openpyxl.styles.Font(bold=True, color="FFFFFF", size=11)
    header_fill = openpyxl.styles.PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = openpyxl.styles.Alignment(horizontal="center", vertical="center")
    for row_idx, t in enumerate(rows, 2):
        ws.cell(row=row_idx, column=1, value=t.order_number or "")
        ws.cell(row=row_idx, column=2, value=str(t.date) if t.date else "")
        ws.cell(row=row_idx, column=3, value=str(t.time) if t.time else "")
        ws.cell(row=row_idx, column=4, value=t.sender_name or "")
        ws.cell(row=row_idx, column=5, value=t.sender_tele or "")
        ws.cell(row=row_idx, column=6, value=t.receiver_name or "")
        ws.cell(row=row_idx, column=7, value=t.receiver_tele or "")
        ws.cell(row=row_idx, column=8, value=t.transfered_amount or 0)
        ws.cell(row=row_idx, column=9, value=t.exchange_rate or 0)
        ws.cell(row=row_idx, column=10, value=t.transfer_amount or 0)
        ws.cell(row=row_idx, column=11, value=t.transfer_type.Transfer_type if t.transfer_type else "")
        next_col = 12
        if show_office:
            ws.cell(row=row_idx, column=next_col, value=t.office_name.office_name if t.office_name else "")
            next_col += 1
        ws.cell(row=row_idx, column=next_col, value=t.receiver_region or "")
        ws.cell(row=row_idx, column=next_col + 1, value=t.remarks or "")
        for col in [8, 9, 10]:
            ws.cell(row=row_idx, column=col).number_format = '#,##0.000'
    ws.column_dimensions['A'].width = 12
    ws.column_dimensions['B'].width = 14
    ws.column_dimensions['C'].width = 10
    ws.column_dimensions['D'].width = 18
    ws.column_dimensions['E'].width = 15
    ws.column_dimensions['F'].width = 18
    ws.column_dimensions['G'].width = 15
    ws.column_dimensions['H'].width = 16
    ws.column_dimensions['I'].width = 12
    ws.column_dimensions['J'].width = 16
    ws.column_dimensions['K'].width = 14
    ws.column_dimensions['L'].width = 18
    ws.column_dimensions['M'].width = 16
    ws.column_dimensions['N'].width = 18
    wb.save(response)
    return response


@login_required_custom
def export_office_transfer_reports(request):
    """Download one Excel report per office in a single ZIP archive."""
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    year = request.GET.get("year", "").strip()
    month_from = request.GET.get("month_from", "").strip()
    month_to = request.GET.get("month_to", "").strip()
    if year or month_from or month_to:
        date_from = date_to = ""
    elif not date_from and not date_to:
        date_from = date_to = _libya_today().isoformat()
    elif date_from and not date_to:
        date_to = date_from
    elif date_to and not date_from:
        date_from = date_to

    rows = Database.objects.select_related("office_name", "transfer_type").all()
    if date_from: rows = rows.filter(date__gte=date_from)
    if date_to: rows = rows.filter(date__lte=date_to)
    if year: rows = rows.filter(date__year=year)
    if month_from: rows = rows.filter(date__month__gte=month_from)
    if month_to: rows = rows.filter(date__month__lte=month_to)
    grouped = {}
    for row in rows.order_by("office_name__office_name", "date", "id"):
        name = row.office_name.office_name if row.office_name else "العربي"
        grouped.setdefault(name, []).append(row)

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for office, office_rows in grouped.items():
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.title = "الحوالات"
            sheet.append(["المكتب", "الكود", "التاريخ", "المرسل", "المستلم", "مصري", "السعر", "ليبي", "النوع"])
            for row in office_rows:
                sheet.append([office, row.order_number or row.id, row.date, row.sender_name or "", row.receiver_name or "", row.transfered_amount or 0, row.exchange_rate or 0, row.transfer_amount or 0, row.transfer_type.Transfer_type if row.transfer_type else ""])
            sheet.append([])
            sheet.append(["الإجمالي", "عدد الحوالات", len(office_rows), "مصري", sum(r.transfered_amount or 0 for r in office_rows), "ليبي", sum(r.transfer_amount or 0 for r in office_rows)])
            for column in sheet.columns:
                sheet.column_dimensions[column[0].column_letter].width = min(max(len(str(cell.value or "")) for cell in column) + 2, 28)
            file_data = io.BytesIO()
            workbook.save(file_data)
            safe_name = re.sub(r'[\\/:*?"<>|]+', "_", office).strip() or "العربي"
            bundle.writestr(f"{safe_name}.xlsx", file_data.getvalue())
        if not grouped:
            bundle.writestr("لا توجد حوالات.txt", "لا توجد حوالات في الفترة المحددة.")
    archive.seek(0)
    period = _export_period_label(request)
    response = HttpResponse(archive.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="office_reports_{period}.zip"'
    return response


def _office_pdf_rows(request):
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    year = request.GET.get("year", "").strip()
    month_from = request.GET.get("month_from", "").strip()
    month_to = request.GET.get("month_to", "").strip()
    if year or month_from or month_to:
        date_from = date_to = ""
    elif not date_from and not date_to:
        date_from = date_to = _libya_today().isoformat()
    elif date_from and not date_to:
        date_to = date_from
    elif date_to and not date_from:
        date_from = date_to
    rows = Database.objects.select_related("office_name", "transfer_type").all()
    if date_from: rows = rows.filter(date__gte=date_from)
    if date_to: rows = rows.filter(date__lte=date_to)
    if year: rows = rows.filter(date__year=year)
    if month_from: rows = rows.filter(date__month__gte=month_from)
    if month_to: rows = rows.filter(date__month__lte=month_to)
    grouped = {}
    for row in rows.order_by("office_name__office_name", "date", "id"):
        name = row.office_name.office_name if row.office_name else "العربي"
        key = name.strip() or "العربي"
        group = grouped.setdefault(key, {"name": key, "rows": [], "office_ids": set()})
        if row.office_name:
            group["office_ids"].add(row.office_name.id)
        group["rows"].append(row)
    return grouped, date_from, date_to


@login_required_custom
def office_pdf_batch(request):
    grouped, date_from, date_to = _office_pdf_rows(request)
    params = {k: request.GET.get(k, "") for k in ("date_from", "date_to", "year", "month_from", "month_to") if request.GET.get(k, "")}
    links = []
    for office_name, group in grouped.items():
        query = dict(params)
        query["office_name"] = office_name
        links.append({"name": group["name"], "count": len(group["rows"]), "url": reverse("office_report") + "?" + urlencode(query)})
    return render(request, "office_pdf_batch.html", {"links": links, "date_from": date_from, "date_to": date_to})


@login_required_custom
def export_office_pdf_batch(request):
    """Download all visible office PDF reports as one ZIP archive."""
    grouped, date_from, date_to = _office_pdf_rows(request)
    archive = io.BytesIO()
    base_query = request.GET.copy()
    base_query.pop("office_name", None)

    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for office_name in grouped:
            pdf_request = request
            pdf_request.GET = base_query.copy()
            pdf_request.GET["office_name"] = office_name
            response = export_office_pdf(pdf_request)
            if response.status_code != 200 or response.get("Content-Type", "").split(";")[0] != "application/pdf":
                continue
            safe_name = re.sub(r'[\\/:*?"<>|]+', "_", office_name).strip() or "العربي"
            filename = f"تقرير_{safe_name}_من_{date_from}_الى_{date_to}.pdf"
            bundle.writestr(filename, response.content)
        if not grouped:
            bundle.writestr("لا توجد تقارير.txt", "لا توجد حوالات في الفترة المحددة.")

    archive.seek(0)
    period = _export_period_label(request)
    result = HttpResponse(archive.getvalue(), content_type="application/zip")
    result["Content-Disposition"] = f'attachment; filename="office_pdf_reports_{period}.zip"'
    return result


def _office_report_context(request, pdf=False):
    grouped, date_from, date_to = _office_pdf_rows(request)
    office_name = request.GET.get("office_name", "").strip()
    group = grouped.get(office_name)
    if not group:
        return None
    rows = group["rows"]
    logo_src = ""
    try:
        setting = SystemSetting.get()
        if setting.company_logo:
            if pdf:
                from pathlib import Path
                logo_src = Path(setting.company_logo.path).resolve().as_uri()
            else:
                logo_src = setting.company_logo.url
    except Exception:
        pass
    if not logo_src:
        static_logo = os.path.join(settings.BASE_DIR, "access_app", "static", "images", "logo.jpeg")
        if os.path.exists(static_logo):
            from pathlib import Path
            logo_src = Path(static_logo).resolve().as_uri() if pdf else "/static/images/logo.jpeg"
    query = {key: request.GET.get(key, "") for key in ("date_from", "date_to", "year", "month_from", "month_to", "office_name") if request.GET.get(key, "")}
    batch_query = {key: value for key, value in query.items() if key != "office_name"}
    return {
        "office_name": group["name"], "date_from": date_from, "date_to": date_to,
        "rows": rows, "count": len(rows),
        "total_egp": sum(row.transfered_amount or 0 for row in rows),
        "total_lyd": sum(row.transfer_amount or 0 for row in rows),
        "logo_src": logo_src, "pdf_url": reverse("export_office_pdf") + "?" + urlencode(query),
        "back_url": reverse("office_pdf_batch") + ("?" + urlencode(batch_query) if batch_query else ""),
    }


@login_required_custom
def office_report(request):
    context = _office_report_context(request)
    if not context:
        return HttpResponse("لا توجد حوالات لهذا المكتب في الفترة المحددة.", status=404, content_type="text/plain; charset=utf-8")
    return render(request, "office_report.html", context)


@login_required_custom
def export_office_pdf(request):
    # The HTML/CSS report is rendered by wkhtmltopdf on the production server,
    # preserving the RTL layout, colors, repeated table header, and print CSS.
    html_context = _office_report_context(request, pdf=True)
    if html_context:
        html = render_to_string("office_report.html", {**html_context, "is_pdf": True})
        import tempfile
        with tempfile.TemporaryDirectory() as temp_dir:
            html_path = os.path.join(temp_dir, "office_report.html")
            pdf_path = os.path.join(temp_dir, "office_report.pdf")
            with open(html_path, "w", encoding="utf-8") as html_file:
                html_file.write(html)
            command = ["wkhtmltopdf", "--enable-local-file-access", "--print-media-type", "--quiet", html_path, pdf_path]
            result = subprocess.run(command, capture_output=True, timeout=60)
            if result.returncode == 0 and os.path.exists(pdf_path):
                with open(pdf_path, "rb") as pdf_file:
                    content = pdf_file.read()
                safe_name = re.sub(r'[\\/:*?"<>|]+', "_", html_context["office_name"]).strip() or "العربي"
                filename = f"تقرير_{safe_name}_من_{html_context['date_from']}_الى_{html_context['date_to']}.pdf"
                response = HttpResponse(content, content_type="application/pdf")
                response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
                return response
    # Keep the existing ReportLab implementation as a local fallback.
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    import arabic_reshaper
    from bidi.algorithm import get_display

    grouped, date_from, date_to = _office_pdf_rows(request)
    office_name = request.GET.get("office_name", "").strip()
    group = grouped.get(office_name)
    if not group:
        return HttpResponse("لا توجد حوالات لهذا المكتب في الفترة المحددة.", status=404, content_type="text/plain; charset=utf-8")
    font_path = next((p for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf") if os.path.exists(p)), None)
    font_name = "Helvetica"
    if font_path:
        font_name = "OfficeArabic"
        pdfmetrics.registerFont(TTFont(font_name, font_path))
    def ar(value):
        text = str(value or "")
        return get_display(arabic_reshaper.reshape(text)) if font_path else text
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=14*mm, leftMargin=14*mm, topMargin=42*mm, bottomMargin=22*mm)
    styles = getSampleStyleSheet()
    company_style = ParagraphStyle("officeCompany", parent=styles["Title"], fontName=font_name, alignment=TA_CENTER, fontSize=13, leading=18, textColor=colors.HexColor("#64748b"))
    title = ParagraphStyle("officeTitle", parent=styles["Title"], fontName=font_name, alignment=TA_CENTER, fontSize=22, leading=29, textColor=colors.HexColor("#12355b"), spaceAfter=3)
    normal = ParagraphStyle("officeNormal", parent=styles["Normal"], fontName=font_name, alignment=TA_CENTER, fontSize=10.5, leading=16, textColor=colors.HexColor("#475569"))
    head_style = ParagraphStyle("officeHead", parent=normal, alignment=TA_CENTER, fontSize=9.5, leading=13, textColor=colors.white)
    cell_style = ParagraphStyle("officeCell", parent=normal, alignment=TA_RIGHT, fontSize=9.2, leading=13)
    num_style = ParagraphStyle("officeNum", parent=cell_style, alignment=TA_CENTER)
    summary_label = ParagraphStyle("officeSummaryLabel", parent=normal, fontName=font_name, fontSize=8.5, leading=12, textColor=colors.white)
    summary_value = ParagraphStyle("officeSummaryValue", parent=normal, fontName=font_name, fontSize=13, leading=18, textColor=colors.HexColor("#12355b"))
    def on_page(canvas, document):
        width, height = landscape(A4)
        green = colors.HexColor("#003c32")
        dark_green = colors.HexColor("#002d26")
        gold = colors.HexColor("#d6a62b")
        cream = colors.HexColor("#fbfaf5")
        canvas.saveState()
        canvas.setFillColor(cream)
        canvas.rect(0, 0, width, height, fill=1, stroke=0)
        canvas.setFillColor(green)
        canvas.rect(0, height - 39*mm, width, 39*mm, fill=1, stroke=0)
        canvas.setStrokeColor(gold)
        canvas.setLineWidth(1.3)
        canvas.line(12*mm, height - 40*mm, width - 12*mm, height - 40*mm)
        canvas.line(12*mm, height - 42*mm, width - 12*mm, height - 42*mm)
        canvas.setFillColor(gold)
        canvas.setFont(font_name, 22)
        canvas.drawCentredString(width / 2, height - 17*mm, ar("شركة العربي"))
        canvas.setFont(font_name, 12)
        canvas.drawCentredString(width / 2, height - 26*mm, ar("للحوالات المالية"))
        # Branded office badge in the upper-left area.
        canvas.setFillColor(dark_green)
        canvas.setStrokeColor(gold)
        canvas.roundRect(14*mm, height - 34*mm, 60*mm, 22*mm, 3*mm, fill=1, stroke=1)
        canvas.setFillColor(colors.white)
        canvas.setFont(font_name, 10)
        canvas.drawCentredString(44*mm, height - 20*mm, ar("تقرير حوالات"))
        canvas.setFillColor(colors.HexColor("#f7d774"))
        canvas.setFont(font_name, 10)
        canvas.drawCentredString(44*mm, height - 29*mm, ar(f"مكتب {group['name']}"))
        canvas.setFillColor(dark_green)
        canvas.rect(0, 0, width, 11*mm, fill=1, stroke=0)
        canvas.setStrokeColor(gold)
        canvas.line(0, 11*mm, width, 11*mm)
        canvas.setFillColor(colors.HexColor("#fffdf5"))
        canvas.setStrokeColor(gold)
        canvas.roundRect(18*mm, 14*mm, 72*mm, 13*mm, 2*mm, fill=1, stroke=1)
        canvas.roundRect(width - 90*mm, 14*mm, 72*mm, 13*mm, 2*mm, fill=1, stroke=1)
        canvas.setFillColor(dark_green)
        canvas.setFont(font_name, 9)
        canvas.drawCentredString(54*mm, 22*mm, ar("إعداد التقرير"))
        canvas.drawCentredString(width - 54*mm, 22*mm, ar("مراجعة واعتماد"))
        canvas.setStrokeColor(colors.HexColor("#64748b"))
        canvas.setLineWidth(.5)
        canvas.line(30*mm, 17*mm, 78*mm, 17*mm)
        canvas.line(width - 78*mm, 17*mm, width - 30*mm, 17*mm)
        canvas.setFillColor(colors.HexColor("#f7d774"))
        canvas.setFont(font_name, 8)
        canvas.drawCentredString(width / 2, 4*mm, ar("تقرير رسمي — شركة العربي للحوالات المالية"))
        canvas.restoreState()

    title_banner = Table([[Paragraph(ar(f"تقرير حوالات مكتب {group['name']}"), title)]], colWidths=[235*mm])
    title_banner.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#f2d37c")), ("BOX", (0,0), (-1,-1), 1.2, colors.HexColor("#b88718")), ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("TOPPADDING", (0,0), (-1,-1), 4), ("BOTTOMPADDING", (0,0), (-1,-1), 4)]))
    story = [title_banner, Paragraph(ar(f"الفترة: {date_from} — {date_to}"), normal), Spacer(1, 4*mm)]
    p = lambda value, style=cell_style: Paragraph(ar(value), style)
    report_sender = "شركة العربي للحوالات المالية"
    total_egp = sum(r.transfered_amount or 0 for r in group["rows"])
    total_lyd = sum(r.transfer_amount or 0 for r in group["rows"])
    summary = Table([
        [Paragraph(ar("عدد الحوالات"), summary_label), Paragraph(ar("إجمالي المبلغ المصري"), summary_label), Paragraph(ar("إجمالي المبلغ الليبي"), summary_label)],
        [Paragraph(ar(len(group["rows"])), summary_value), Paragraph(ar(f"{total_egp:,.3f} ج.م"), summary_value), Paragraph(ar(f"{total_lyd:,.3f} د.ل"), summary_value)],
    ], colWidths=[70*mm, 70*mm, 70*mm])
    summary.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#003c32")), ("BACKGROUND", (0,1), (-1,1), colors.HexColor("#fff8df")), ("BOX", (0,0), (-1,-1), 1, colors.HexColor("#d6a62b")), ("INNERGRID", (0,0), (-1,-1), .6, colors.HexColor("#d6a62b")), ("ALIGN", (0,0), (-1,-1), "CENTER"), ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("TOPPADDING", (0,0), (-1,-1), 6), ("BOTTOMPADDING", (0,0), (-1,-1), 6)]))
    story.extend([summary, Spacer(1, 7*mm)])
    data = [[p("نوع التحويل", head_style), p("المبلغ الليبي", head_style), p("سعر الصرف", head_style), p("المبلغ المصري", head_style), p("المستلم", head_style), p("المرسل", head_style), p("التاريخ", head_style), p("رقم الحوالة", head_style)]]
    for row in group["rows"]:
        receiver_cell = [p(row.receiver_name or "-"), p(row.receiver_tele or "-", num_style)]
        data.append([p(row.transfer_type.Transfer_type if row.transfer_type else "-"), p(f"{row.transfer_amount or 0:,.3f}", num_style), p(f"{row.exchange_rate or 0:,.3f}", num_style), p(f"{row.transfered_amount or 0:,.3f}", num_style), receiver_cell, p(report_sender), p(row.date, num_style), p(row.order_number or row.id, num_style)])
    data.append([p("الإجمالي", head_style), p(f"{total_lyd:,.3f}", head_style), p("—", head_style), p(f"{total_egp:,.3f}", head_style), p(f"{len(group['rows'])} حوالة", head_style), p("", head_style), p("", head_style), p("", head_style)])
    table = Table(data, repeatRows=1, colWidths=[28*mm, 31*mm, 25*mm, 34*mm, 43*mm, 58*mm, 29*mm, 34*mm])
    table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#12355b")), ("BACKGROUND", (0,-1), (-1,-1), colors.HexColor("#0f766e")), ("GRID", (0,0), (-1,-1), .45, colors.HexColor("#cbd5e1")), ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("ROWBACKGROUNDS", (0,1), (-1,-2), [colors.white, colors.HexColor("#f8fafc")]), ("TOPPADDING", (0,0), (-1,-1), 8), ("BOTTOMPADDING", (0,0), (-1,-1), 8)]))
    story.append(table)
    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    safe_name = re.sub(r'[\\/:*?"<>|]+', "_", group["name"]).strip() or "العربي"
    filename = f"تقرير_{safe_name}_من_{date_from}_الى_{date_to}.pdf"
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response


def export_capital_excel(request):
    q = request.GET.get("q", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    client_id = request.GET.get("client", "").strip()
    year = request.GET.get("year", "").strip()
    month_from = request.GET.get("month_from", "").strip()
    month_to = request.GET.get("month_to", "").strip()
    rows = Capital.objects.select_related("client").order_by("-date", "-id")
    if q:
        rows = rows.filter(models.Q(cash_in__icontains=q) | models.Q(libyan_cash__icontains=q) | models.Q(exchange_rate__icontains=q) | models.Q(remarks__icontains=q) | models.Q(client__name__icontains=q))
    if date_from: rows = rows.filter(date__gte=date_from)
    if date_to: rows = rows.filter(date__lte=date_to)
    if client_id: rows = rows.filter(client_id=client_id)
    if year: rows = rows.filter(date__year=year)
    if month_from: rows = rows.filter(date__month__gte=month_from)
    if month_to: rows = rows.filter(date__month__lte=month_to)
    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    filename = f"تقرير-الأرصدة-{_export_period_label(request)}.xlsx"
    response["Content-Disposition"] = f"attachment; filename=capital.xlsx; filename*=UTF-8''{quote(filename)}"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "الأرصدة"
    headers = ["التاريخ", "العميل", "وارد نقدي", "نقدي ليبي", "سعر الصرف", "نوع الإيداع", "ملاحظات"]
    header_font = openpyxl.styles.Font(bold=True, color="FFFFFF", size=11)
    header_fill = openpyxl.styles.PatternFill(start_color="059669", end_color="059669", fill_type="solid")
    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = openpyxl.styles.Alignment(horizontal="center", vertical="center")
    for row_idx, c in enumerate(rows, 2):
        ws.cell(row=row_idx, column=1, value=str(c.date) if c.date else "")
        ws.cell(row=row_idx, column=2, value=c.client.name if c.client else "")
        ws.cell(row=row_idx, column=3, value=c.cash_in or 0)
        ws.cell(row=row_idx, column=4, value=c.libyan_cash or 0)
        ws.cell(row=row_idx, column=5, value=c.exchange_rate or 0)
        ws.cell(row=row_idx, column=6, value=c.in_type or "")
        ws.cell(row=row_idx, column=7, value=c.remarks or "")
        for col in [3, 4, 5]:
            ws.cell(row=row_idx, column=col).number_format = '#,##0.000'
    ws.column_dimensions['A'].width = 14
    ws.column_dimensions['B'].width = 20
    ws.column_dimensions['C'].width = 16
    ws.column_dimensions['D'].width = 16
    ws.column_dimensions['E'].width = 12
    ws.column_dimensions['F'].width = 14
    ws.column_dimensions['G'].width = 22
    wb.save(response)
    return response


def import_transfers_excel(request):
    if request.method != "POST" or "excel_file" not in request.FILES:
        return redirect("import_whatsapp")
    try:
        wb = openpyxl.load_workbook(request.FILES["excel_file"])
        ws = wb.active
        created = 0
        errors = []
        ahmed = ClientBalance.objects.filter(name__contains="أحمد ياسين").first()
        from_system, _ = FromSource.objects.get_or_create(from_field="نظام")
        order_num_str = _next_order_number()
        order_num_parts = order_num_str.rsplit("-", 1)
        order_num_seq = int(order_num_parts[-1]) if len(order_num_parts) > 1 else 1
        order_num_prefix = "-".join(order_num_parts[:-1]) + "-" if len(order_num_parts) > 1 else order_num_str
        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
            try:
                if not row or not row[0]:
                    continue
                amount_egp = float(row[7] or 0)
                rate = float(row[8] or 0)
                amount_lyd = float(row[9] or 0)
                if amount_egp <= 0:
                    continue
                if ahmed:
                    ahmed.egp_balance -= amount_egp
                    ahmed.lyd_balance += amount_lyd
                    ahmed.save()
                tt_name = str(row[10] or "كاش").strip()
                tt, _ = TransferType.objects.get_or_create(Transfer_type=tt_name)
                office_name_str = str(row[11] or "").strip()
                office_obj = None
                if office_name_str:
                    office_obj, _ = OfficeName.objects.get_or_create(office_name=office_name_str)
                Database.objects.create(
                    order_number=str(row[0] or f"{order_num_prefix}{order_num_seq:03d}"),
                    date=datetime.strptime(str(row[1]), "%Y-%m-%d").date() if row[1] else datetime.now().date(),
                    time=datetime.strptime(str(row[2]), "%H:%M:%S").time() if row[2] else datetime.now().time(),
                    sender_name=str(row[3] or ""),
                    sender_tele=str(row[4] or ""),
                    receiver_name=str(row[5] or ""),
                    receiver_tele=str(row[6] or ""),
                    transfered_amount=amount_egp,
                    exchange_rate=rate,
                    transfer_amount=amount_lyd,
                    transfer_type=tt,
                    office_name=office_obj,
                    receiver_region=str(row[12] or ""),
                    remarks=str(row[13] or ""),
                    from_source=from_system,
                )
                created += 1
                order_num_seq += 1
            except Exception as e:
                errors.append(f"صف {row_idx}: {e}")
        if created:
            messages.success(request, f"✅ تم استيراد {created} حوالة من ملف Excel بنجاح.")
        for err in errors:
            messages.error(request, f"❌ {err}")
    except Exception as e:
        messages.error(request, f"❌ خطأ في قراءة الملف: {e}")
    return redirect("import_whatsapp")


def import_capital_excel(request):
    if request.method != "POST" or "excel_file" not in request.FILES:
        return redirect("import_balance")
    client_id = request.POST.get("client_id")
    if not client_id:
        messages.error(request, "❌ يجب اختيار العميل أولاً.")
        return redirect("import_balance")
    client = get_object_or_404(ClientBalance, id=client_id)
    try:
        wb = openpyxl.load_workbook(request.FILES["excel_file"])
        ws = wb.active
        created = 0
        for row in ws.iter_rows(min_row=2, values_only=True):
            try:
                if not row or not row[2]:
                    continue
                egp = float(row[2] or 0)
                lyd = float(row[3] or 0)
                rate = float(row[4] or 0)
                if egp <= 0:
                    continue
                date_str = str(row[0]) if row[0] else ""
                if date_str and "-" in date_str:
                    date_val = datetime.strptime(date_str, "%Y-%m-%d").date()
                else:
                    date_val = datetime.now().date()
                client.egp_balance += egp
                client.lyd_balance += lyd
                Capital.objects.create(
                    cash_in=egp,
                    libyan_cash=lyd,
                    exchange_rate=rate,
                    date=date_val,
                    in_type=str(row[5] or "إيداع"),
                    remarks=str(row[6] or ""),
                    client=client,
                )
                created += 1
            except Exception:
                pass
        client.save()
        if created:
            messages.success(request, f"✅ تم استيراد {created} رصيد لحساب {client.name} من ملف Excel.")
    except Exception as e:
        messages.error(request, f"❌ خطأ في قراءة الملف: {e}")
    return redirect("import_balance")


@csrf_exempt
def quick_client(request):
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        if not name:
            return JsonResponse({"error": "الاسم مطلوب"}, status=400)
        client = ClientBalance.objects.create(name=name)
        return JsonResponse({"id": client.id, "name": client.name})
    return JsonResponse({"error": "method not allowed"}, status=405)


@csrf_exempt
def quick_office(request):
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        code = request.POST.get("code", "").strip()
        if not name:
            return JsonResponse({"error": "الاسم مطلوب"}, status=400)
        office, _ = OfficeName.objects.get_or_create(office_name=name, defaults={"code": code})
        return JsonResponse({"id": office.id, "name": office.office_name, "code": office.code})
    return JsonResponse({"error": "method not allowed"}, status=405)


def transaction_receipt(request, id):
    t = get_object_or_404(Database, id=id)
    return render(request, "transaction_receipt.html", {"t": t})


def profits_report(request):
    from datetime import datetime

    year = request.GET.get("year", "")
    month_from_raw = request.GET.get("month_from", "").strip()
    month_to_raw = request.GET.get("month_to", "").strip()
    month_filter_selected = bool(month_from_raw or month_to_raw)
    month_from = month_from_raw
    month_to = month_to_raw
    date_from_raw = request.GET.get("date_from", "").strip()
    date_to_raw = request.GET.get("date_to", "").strip()

    if not year:
        year = datetime.now().year
    try:
        year = int(year)
    except (TypeError, ValueError):
        year = datetime.now().year

    try:
        month_from = int(month_from_raw) if month_from_raw else 0
    except ValueError:
        month_from = 0
    try:
        month_to = int(month_to_raw) if month_to_raw else 0
    except ValueError:
        month_to = 0
    # A single selected month applies to both ends.  Also normalize a
    # reversed range so the queryset always covers the intended months.
    if month_filter_selected:
        if not month_from:
            month_from = month_to
        if not month_to:
            month_to = month_from
        if month_from > month_to:
            month_from, month_to = month_to, month_from

    month_names = {
        1: "يناير", 2: "فبراير", 3: "مارس", 4: "أبريل",
        5: "مايو", 6: "يونيو", 7: "يوليو", 8: "أغسطس",
        9: "سبتمبر", 10: "أكتوبر", 11: "نوفمبر", 12: "ديسمبر",
    }

    try:
        date_from = datetime.strptime(date_from_raw, "%Y-%m-%d").date() if date_from_raw else None
        date_to = datetime.strptime(date_to_raw, "%Y-%m-%d").date() if date_to_raw else None
    except ValueError:
        date_from, date_to = None, None
    # A selected month takes priority over day filters. Without any filter,
    # show today's transfers, deposits, and profit instead of the whole year.
    if month_filter_selected:
        date_from = date_to = None
    elif not date_from_raw and not date_to_raw:
        date_from = date_to = _libya_today()
        date_from_raw = date_to_raw = date_from.strftime("%Y-%m-%d")
    if date_from and not date_to:
        date_to = date_from
    if date_to and not date_from:
        date_from = date_to
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    if date_from and date_to:
        if date_from == date_to:
            report_filename_date = date_from.strftime("%Y-%m-%d")
        else:
            report_filename_date = f"{date_from.strftime('%Y-%m-%d')}_الى_{date_to.strftime('%Y-%m-%d')}"
    else:
        report_filename_date = datetime.now().strftime("%Y-%m-%d")
    if date_from and date_to:
        periods = []
        cursor = date_from.replace(day=1)
        end_month = date_to.replace(day=1)
        while cursor <= end_month:
            periods.append((cursor.year, cursor.month))
            cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
        year = date_from.year
        internal_month_from, internal_month_to = date_from.month, date_to.month
    else:
        internal_month_from, internal_month_to = month_from, month_to
        periods = [(year, m) for m in range(internal_month_from, internal_month_to + 1)] if month_filter_selected else []

    if date_from and date_to:
        if date_from == date_to:
            report_filename = f"تقرير_الأرباح_اليومي_من_{date_from:%Y-%m-%d}_الى_{date_to:%Y-%m-%d}.pdf"
        else:
            report_filename = f"تقرير_الأرباح_من_{date_from:%Y-%m-%d}_الى_{date_to:%Y-%m-%d}.pdf"
    else:
        report_filename = f"تقرير_الأرباح_الشهري_من_شهر_{internal_month_from:02d}-{year}_الى_شهر_{internal_month_to:02d}-{year}.pdf"

    data = []
    total_profit = 0
    total_db_egp = 0
    total_db_lyd = 0
    total_cap_egp = 0
    total_cap_lyd = 0
    total_egp_to_lyd = 0
    total_lyd_surplus = 0

    for period_year, m in periods:
        tx_qs = Database.objects.filter(date__year=period_year, date__month=m)
        cap_qs = Capital.objects.filter(date__year=period_year, date__month=m)
        if date_from and date_to:
            tx_qs = tx_qs.filter(date__gte=date_from, date__lte=date_to)
            cap_qs = cap_qs.filter(date__gte=date_from, date__lte=date_to)

        db_egp = tx_qs.aggregate(t=Sum("transfered_amount"))["t"] or 0
        db_lyd = tx_qs.aggregate(t=Sum("transfer_amount"))["t"] or 0
        cap_egp = cap_qs.aggregate(t=Sum("cash_in"))["t"] or 0
        cap_lyd = cap_qs.aggregate(t=Sum("libyan_cash"))["t"] or 0

        avg_rate = round(cap_egp / cap_lyd, 3) if cap_lyd else 0
        egypt_surplus_egp = cap_egp - db_egp
        egypt_surplus_lyd = egypt_surplus_egp / avg_rate if avg_rate else 0
        lyd_surplus = cap_lyd - db_lyd
        profit = egypt_surplus_lyd - lyd_surplus if avg_rate else 0

        total_db_egp += db_egp
        total_db_lyd += db_lyd
        total_cap_egp += cap_egp
        total_cap_lyd += cap_lyd
        total_egp_to_lyd += egypt_surplus_lyd
        total_lyd_surplus += lyd_surplus
        total_profit += profit

        db_avg_rate = round(db_egp / db_lyd, 3) if db_lyd else 0
        cap_avg_rate = round(cap_egp / cap_lyd, 3) if cap_lyd else 0

        data.append({
            "month": m,
            "month_name": f"{month_names[m]} {period_year}" if len({p[0] for p in periods}) > 1 else month_names[m],
            "db_egp": db_egp,
            "db_lyd": db_lyd,
            "cap_egp": cap_egp,
            "cap_lyd": cap_lyd,
            "egp_surplus": cap_egp - db_egp,
            "avg_rate": avg_rate,
            "db_avg_rate": db_avg_rate,
            "cap_avg_rate": cap_avg_rate,
            "egp_to_lyd": egypt_surplus_lyd,
            "lyd_surplus": lyd_surplus,
            "profit": profit,
        })

    # Daily report details and weekly comparison data for the selected period.
    if date_from and date_to:
        daily_start, daily_end = date_from, date_to
    elif periods:
        first_year, first_month = periods[0]
        last_year, last_month = periods[-1]
        daily_start = datetime(first_year, first_month, 1).date()
        next_month = datetime(last_year + (1 if last_month == 12 else 0), 1 if last_month == 12 else last_month + 1, 1).date()
        daily_end = next_month - timedelta(days=1)
    else:
        daily_start = daily_end = datetime.now().date()

    daily_data = []
    cursor = daily_start
    while cursor <= daily_end:
        day_tx = Database.objects.filter(date=cursor)
        day_cap = Capital.objects.filter(date=cursor)
        day_db_egp = float(day_tx.aggregate(t=Sum("transfered_amount"))["t"] or 0)
        day_db_lyd = float(day_tx.aggregate(t=Sum("transfer_amount"))["t"] or 0)
        day_cap_egp = float(day_cap.aggregate(t=Sum("cash_in"))["t"] or 0)
        day_cap_lyd = float(day_cap.aggregate(t=Sum("libyan_cash"))["t"] or 0)
        day_cap_rate = round(day_cap_egp / day_cap_lyd, 3) if day_cap_lyd else 0
        day_db_rate = round(day_db_egp / day_db_lyd, 3) if day_db_lyd else 0
        day_egp_surplus = day_cap_egp - day_db_egp
        day_lyd_surplus = day_cap_lyd - day_db_lyd
        day_egp_to_lyd = day_egp_surplus / day_cap_rate if day_cap_rate else 0
        day_profit = day_egp_to_lyd - day_lyd_surplus if day_cap_rate else 0
        daily_data.append({
            "date": cursor.strftime("%Y-%m-%d"),
            "day_name": cursor.strftime("%d/%m"),
            "cap_egp": round(day_cap_egp, 2),
            "db_egp": round(day_db_egp, 2),
            "egp_surplus": round(day_egp_surplus, 2),
            "cap_lyd": round(day_cap_lyd, 2),
            "db_lyd": round(day_db_lyd, 2),
            "lyd_surplus": round(day_lyd_surplus, 2),
            "cap_avg_rate": day_cap_rate,
            "db_avg_rate": day_db_rate,
            "profit": round(day_profit, 2),
        })
        cursor += timedelta(days=1)

    weekly_data = []
    for week_number in range(1, ((daily_end - daily_start).days // 7) + 2):
        week_days = daily_data[(week_number - 1) * 7:week_number * 7]
        if not week_days:
            break
        weekly_data.append({
            "label": f"الأسبوع {week_number}",
            "profit": round(sum(item["profit"] for item in week_days), 2),
            "deposits": round(sum(item["cap_egp"] for item in week_days), 2),
            "transfers": round(sum(item["db_egp"] for item in week_days), 2),
        })
    weekly_data = [item for item in weekly_data if item["deposits"] or item["transfers"] or item["profit"]]
    for item in weekly_data:
        item["difference"] = round(item["deposits"] - item["transfers"], 2)
    active_daily = [item for item in daily_data if item["cap_egp"] or item["db_egp"]]
    daily_best = max(active_daily, key=lambda item: item["profit"]) if active_daily else {"day_name": "-", "profit": 0}
    daily_lowest = min(active_daily, key=lambda item: item["profit"]) if active_daily else {"day_name": "-", "profit": 0}
    negative_daily = [item for item in active_daily if item["profit"] < 0]
    daily_worst = min(negative_daily, key=lambda item: item["profit"]) if negative_daily else None
    daily_chart_data = daily_data if len(daily_data) <= 62 else active_daily
    if date_from and date_to and date_from == date_to:
        flow_chart_data = [{
            "label": daily_data[0]["day_name"] if daily_data else date_from.strftime("%d/%m"),
            "deposits": daily_data[0]["cap_egp"] if daily_data else 0,
            "transfers": daily_data[0]["db_egp"] if daily_data else 0,
            "difference": daily_data[0]["egp_surplus"] if daily_data else 0,
        }]
    else:
        flow_chart_data = [{
            "label": item["month_name"],
            "deposits": float(item["cap_egp"]),
            "transfers": float(item["db_egp"]),
            "difference": float(item["egp_surplus"]),
        } for item in data if item["cap_egp"] or item["db_egp"]]

    months = [
        (1, "يناير"), (2, "فبراير"), (3, "مارس"), (4, "أبريل"),
        (5, "مايو"), (6, "يونيو"), (7, "يوليو"), (8, "أغسطس"),
        (9, "سبتمبر"), (10, "أكتوبر"), (11, "نوفمبر"), (12, "ديسمبر"),
    ]
    current_year = datetime.now().year
    years = list(range(current_year - 2, current_year + 3))

    total_db_avg_rate = round(total_db_egp / total_db_lyd, 3) if total_db_lyd else 0
    total_cap_avg_rate = round(total_cap_egp / total_cap_lyd, 3) if total_cap_lyd else 0
    total_egp_balance = total_cap_egp - total_db_egp
    active_profit_periods = [item for item in data if item["cap_egp"] or item["db_egp"]]
    best_profit_period = max(active_profit_periods, key=lambda item: item["profit"]) if active_profit_periods else {"month_name": "-", "profit": 0}
    worst_profit_period = min(active_profit_periods, key=lambda item: item["profit"]) if active_profit_periods else {"month_name": "-", "profit": 0}
    profit_period_average = round(total_profit / len(active_profit_periods), 2) if active_profit_periods else 0
    profit_driver = "توازن حجم التحويلات مع سعر الصرف"
    if active_profit_periods:
        average_transfers = sum(float(item["db_egp"]) for item in active_profit_periods) / len(active_profit_periods)
        average_rate = sum(float(item["avg_rate"]) for item in active_profit_periods if item["avg_rate"]) / max(1, len([item for item in active_profit_periods if item["avg_rate"]]))
        driver_bits = []
        if float(best_profit_period["db_egp"]) > average_transfers * 1.1:
            driver_bits.append("ارتفاع حجم التحويلات")
        if average_rate and float(best_profit_period["avg_rate"]) < average_rate * 0.98:
            driver_bits.append("انخفاض متوسط سعر الصرف")
        if driver_bits:
            profit_driver = " و ".join(driver_bits)

    return render(request, "profits_report.html", {
        "title": "تقرير الأرباح",
        "data": data,
        "year": year,
        # Keep month controls empty when the active filter is a day range.
        # The internal month values above are only used to build the report
        # periods and must not be sent back by the form.
        "month_from": month_from if month_filter_selected else "",
        "month_to": month_to if month_filter_selected else "",
        "date_from": date_from_raw,
        "date_to": date_to_raw,
        "report_filename_date": report_filename_date,
        "report_print_filename": report_filename,
        "years": years,
        "months": months,
        "total_db_egp": total_db_egp,
        "total_db_lyd": total_db_lyd,
        "total_cap_egp": total_cap_egp,
        "total_cap_lyd": total_cap_lyd,
        "total_egp_to_lyd": total_egp_to_lyd,
        "total_lyd_surplus": total_lyd_surplus,
        "total_egp_balance": total_egp_balance,
        "total_db_avg_rate": total_db_avg_rate,
        "total_cap_avg_rate": total_cap_avg_rate,
        "total_profit": total_profit,
        "peak_profit_day": best_profit_period,
        "loss_profit_day": worst_profit_period,
        "best_month": best_profit_period,
        "worst_month": worst_profit_period,
        "profit_period_average": profit_period_average,
        "profit_driver": profit_driver,
        "daily_data": daily_data,
        "weekly_data": weekly_data,
        "daily_best": daily_best,
        "daily_lowest": daily_lowest,
        "daily_worst": daily_worst,
        "daily_chart_data": daily_chart_data,
        "flow_chart_data": flow_chart_data,
    })


def export_profits_report(request):
    from datetime import datetime
    from urllib.parse import quote
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from django.http import HttpResponse

    year = int(request.GET.get("year", datetime.now().year))
    month_from_raw = request.GET.get("month_from", "").strip()
    month_to_raw = request.GET.get("month_to", "").strip()
    month_filter_selected = bool(month_from_raw or month_to_raw)
    month_from = int(month_from_raw) if month_from_raw else 0
    month_to = int(month_to_raw) if month_to_raw else month_from
    if month_from == 0 and month_to:
        month_from = month_to
    date_from_raw = request.GET.get("date_from", "").strip()
    date_to_raw = request.GET.get("date_to", "").strip()
    try:
        date_from = datetime.strptime(date_from_raw, "%Y-%m-%d").date() if date_from_raw else None
        date_to = datetime.strptime(date_to_raw, "%Y-%m-%d").date() if date_to_raw else None
    except ValueError:
        date_from, date_to = None, None
    if month_filter_selected:
        date_from = date_to = None
    elif not date_from_raw and not date_to_raw:
        date_from = date_to = _libya_today()
    if date_from and not date_to:
        date_to = date_from
    if date_to and not date_from:
        date_from = date_to
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    if date_from and date_to:
        periods = []
        cursor = date_from.replace(day=1)
        end_month = date_to.replace(day=1)
        while cursor <= end_month:
            periods.append((cursor.year, cursor.month))
            cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
    else:
        periods = [(year, m) for m in range(month_from, month_to + 1)]

    month_names = {
        1: "يناير", 2: "فبراير", 3: "مارس", 4: "أبريل",
        5: "مايو", 6: "يونيو", 7: "يوليو", 8: "أغسطس",
        9: "سبتمبر", 10: "أكتوبر", 11: "نوفمبر", 12: "ديسمبر",
    }
    month_from_name = month_names.get(month_from, "")
    month_to_name = month_names.get(month_to, "")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "تقرير الأرباح"

    header_font = Font(name="Cairo", size=14, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="065f46", end_color="065f46", fill_type="solid")
    ws.merge_cells("A1:L1")
    period_label = f"من {date_from_raw} إلى {date_to_raw}" if date_from and date_to else f"من {month_from_name} الى {month_to_name} {year}"
    ws["A1"] = f"تقرير الأرباح — الفترة {period_label}"
    ws["A1"].font = header_font
    ws["A1"].fill = header_fill
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 40

    sub_font = Font(name="Cairo", size=10, bold=True, color="FFFFFF")
    ws.merge_cells("A2:M2")
    ws["A2"] = "شركة العربي للحوالات المالية"
    ws["A2"].font = sub_font
    ws["A2"].fill = header_fill
    ws["A2"].alignment = Alignment(horizontal="center")
    ws.row_dimensions[2].height = 28

    headers = ["#", "الشهر", "إيداعات (مصري)", "حوالات (مصري)", "فرق مصري", "فرق مصري بالليبي", "إيداعات (ليبي)", "حوالات (ليبي)", "الفرق الليبي", "سعر الحوالات", "سعر الارصدة", "متوسط السعر", "صافي الربح"]
    header_row = 4
    col_header_fill = PatternFill(start_color="f0fdf9", end_color="f0fdf9", fill_type="solid")
    col_header_font = Font(name="Cairo", size=10, bold=True, color="374151")
    thin_border = Border(
        left=Side(style="thin", color="e5e7eb"),
        right=Side(style="thin", color="e5e7eb"),
        top=Side(style="thin", color="e5e7eb"),
        bottom=Side(style="thin", color="e5e7eb"),
    )
    for col_idx, h in enumerate(headers, 1):
        cell = ws.cell(row=header_row, column=col_idx, value=h)
        cell.font = col_header_font
        cell.fill = col_header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = thin_border

    total_db_egp = 0
    total_db_lyd = 0
    total_cap_egp = 0
    total_cap_lyd = 0
    total_egp_to_lyd = 0
    total_lyd_surplus = 0
    total_profit = 0

    row = header_row + 1
    data_font = Font(name="Cairo", size=10)
    profit_pos_font = Font(name="Cairo", size=10, bold=True, color="059669")
    profit_neg_font = Font(name="Cairo", size=10, bold=True, color="dc2626")

    for period_year, m in periods:
        tx_qs = Database.objects.filter(date__year=period_year, date__month=m)
        cap_qs = Capital.objects.filter(date__year=period_year, date__month=m)
        if date_from and date_to:
            tx_qs = tx_qs.filter(date__gte=date_from, date__lte=date_to)
            cap_qs = cap_qs.filter(date__gte=date_from, date__lte=date_to)

        db_egp = tx_qs.aggregate(t=Sum("transfered_amount"))["t"] or 0
        db_lyd = tx_qs.aggregate(t=Sum("transfer_amount"))["t"] or 0
        cap_egp = cap_qs.aggregate(t=Sum("cash_in"))["t"] or 0
        cap_lyd = cap_qs.aggregate(t=Sum("libyan_cash"))["t"] or 0

        avg_rate = round(cap_egp / cap_lyd, 3) if cap_lyd else 0
        egypt_surplus_egp = cap_egp - db_egp
        egypt_surplus_lyd = egypt_surplus_egp / avg_rate if avg_rate else 0
        lyd_surplus = cap_lyd - db_lyd
        profit = egypt_surplus_lyd - lyd_surplus if avg_rate else 0

        total_db_egp += db_egp
        total_db_lyd += db_lyd
        total_cap_egp += cap_egp
        total_cap_lyd += cap_lyd
        total_egp_to_lyd += egypt_surplus_lyd
        total_lyd_surplus += lyd_surplus
        total_profit += profit

        row_label = f"{month_names[m]} {period_year}" if len({p[0] for p in periods}) > 1 else month_names[m]
        row_data = [m, row_label, cap_egp, db_egp, round(egypt_surplus_egp, 2), round(egypt_surplus_lyd, 2), cap_lyd, db_lyd, round(lyd_surplus, 2), round(db_egp / db_lyd, 3) if db_lyd else 0, round(cap_egp / cap_lyd, 3) if cap_lyd else 0, avg_rate, round(profit, 2)]
        for col_idx, val in enumerate(row_data, 1):
            cell = ws.cell(row=row, column=col_idx, value=val)
            cell.font = data_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = thin_border
            if col_idx == 13:
                cell.font = profit_pos_font if profit >= 0 else profit_neg_font
            if col_idx in (10, 11, 12):
                cell.number_format = "0.000"
        row += 1

    total_row = row
    total_fill = PatternFill(start_color="e8f5e9", end_color="e8f5e9", fill_type="solid")
    total_font = Font(name="Cairo", size=10, bold=True)
    total_data = ["", "الإجمالي", total_cap_egp, total_db_egp, round(total_cap_egp - total_db_egp, 2), round(total_egp_to_lyd, 2), total_cap_lyd, total_db_lyd, round(total_lyd_surplus, 2), "—", "—", "—", round(total_profit, 2)]
    for col_idx, val in enumerate(total_data, 1):
        cell = ws.cell(row=total_row, column=col_idx, value=val)
        cell.font = total_font
        cell.fill = total_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = thin_border

    col_widths = [6, 14, 18, 18, 16, 18, 18, 18, 16, 14, 14, 14, 18]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    if date_from and date_to:
        if date_from == date_to:
            saved_period = date_from.strftime("%Y-%m-%d")
        else:
            saved_period = f"{date_from.strftime('%Y-%m-%d')}_الى_{date_to.strftime('%Y-%m-%d')}"
    else:
        saved_period = datetime.now().strftime("%Y-%m-%d")
    filename = f"تقرير-الأرباح-{saved_period}.xlsx"
    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f"attachment; filename=profit-report.xlsx; filename*=UTF-8''{quote(filename)}"
    wb.save(response)
    return response


def edit_capital(request, id):
    obj = get_object_or_404(Capital, id=id)
    if request.method == "POST":
        post_data = request.POST.copy()
        # Accept values submitted by browsers using Arabic/local decimal
        # separators as well as standard HTML number values.
        for field_name in ("amount_egp", "exchange_rate", "amount_lyd"):
            value = (post_data.get(field_name) or "").strip()
            if value:
                post_data[field_name] = _ar_to_western(value).replace(",", ".")
        form = CapitalDepositForm(post_data)
        if form.is_valid():
            new_client = form.cleaned_data["client"]
            amount_egp = form.cleaned_data["amount_egp"]
            exchange_rate = form.cleaned_data["exchange_rate"]
            amount_lyd = round(amount_egp / exchange_rate, 2) if exchange_rate else 0
            old_client = obj.client

            # Move only the difference when an existing deposit is edited.
            # This keeps the client balances in sync without double counting.
            if old_client and old_client.pk == new_client.pk:
                old_client.egp_balance += amount_egp - (obj.cash_in or 0)
                old_client.lyd_balance += amount_lyd - (obj.libyan_cash or 0)
                old_client.save()
            else:
                if old_client:
                    old_client.egp_balance -= obj.cash_in or 0
                    old_client.lyd_balance -= obj.libyan_cash or 0
                    old_client.save()
                new_client.egp_balance += amount_egp
                new_client.lyd_balance += amount_lyd
                new_client.save()

            obj.client = new_client
            obj.cash_in = amount_egp
            obj.libyan_cash = amount_lyd
            obj.exchange_rate = exchange_rate
            obj.date = form.cleaned_data["date"]
            obj.remarks = form.cleaned_data.get("notes", "")
            obj.save()
            messages.success(request, "✅ تم تعديل الرصيد بنجاح.")
            return redirect("capital_list")
        messages.error(request, "❌ لم يتم حفظ التعديل: يرجى التأكد من صحة جميع القيم المدخلة.")
    else:
        form = CapitalDepositForm(initial={
            "client": obj.client,
            "amount_egp": obj.cash_in,
            "amount_lyd": obj.libyan_cash,
            "exchange_rate": obj.exchange_rate,
            "date": obj.date,
            "notes": obj.remarks,
        })
    return render(request, "deposit_form.html", {
        "title": "تعديل رصيد",
        "form": form,
        "submit_label": "تحديث الرصيد",
        "back_url": "capital_list",
        "edit_mode": True,
        "capital_obj": obj,
    })


def edit_transaction(request, id):
    obj = get_object_or_404(Database, id=id)
    clients, total_egp = _get_clients_with_remaining()
    offices = OfficeName.objects.all()
    if request.method == "POST":
        post_data = request.POST.copy()
        client_id = post_data.get("from_source", "")
        if not client_id:
            messages.error(request, "❌ يجب اختيار 'من رصيد' قبل الحفظ.")
            form = DatabaseForm(post_data, instance=obj)
            return render(request, "form.html", {
                "title": "تعديل حوالة",
                "form": form,
                "submit_label": "تحديث الحوالة",
                "clients": clients,
                "total_egp": total_egp,
                "offices": offices,
            })
        client_name = ClientBalance.objects.filter(id=client_id).values_list("name", flat=True).first()
        if client_name:
            from_obj, _ = FromSource.objects.get_or_create(from_field=client_name)
            post_data["from_source"] = from_obj.id
        form = DatabaseForm(post_data, instance=obj)
        if form.is_valid():
            t = form.save()
            return render(request, "transaction_success.html", {"t": t})
    else:
        form = DatabaseForm(instance=obj)
    return render(request, "form.html", {
        "title": "تعديل حوالة",
        "form": form,
        "submit_label": "تحديث الحوالة",
        "clients": clients,
        "total_egp": total_egp,
        "offices": offices,
    })


def dismiss_carryover(request, period):
    if request.method == "POST":
        request.session["carryover_reminder_dismissed"] = period
    return JsonResponse({"ok": True})


def carryover_balance(request):
    clients, total_egp = _get_clients_with_remaining()
    source_year = request.GET.get("source_year") or request.POST.get("source_year") or ""
    source_month = request.GET.get("source_month") or request.POST.get("source_month") or ""
    target_month = request.GET.get("target_month") or request.POST.get("target_month") or ""
    person_id = request.GET.get("person_id") or request.POST.get("person_id") or ""

    selected_client = None
    source_egp = 0
    source_lyd = 0
    source_rate = 0
    carryover_exists = False

    if person_id:
        selected_client = ClientBalance.objects.filter(id=person_id).first()

    if request.method == "POST" and person_id and source_month and source_year and target_month:
        if selected_client:
            sy = int(source_year)
            sm = int(source_month)
            tm = int(target_month)
            carryover_exists = Capital.objects.filter(
                client=selected_client, in_type="ترحيل",
                date__year=sy, date__month=tm,
            ).exists()
            if not carryover_exists:
                dep = Capital.objects.filter(client=selected_client).exclude(in_type="ترحيل").aggregate(total=Sum("cash_in"))["total"] or 0
                used = Database.objects.filter(from_source__from_field__iexact=selected_client.name).aggregate(total=Sum("transfered_amount"))["total"] or 0
                egp = dep - used
                lyd_cap = Capital.objects.filter(client=selected_client).exclude(in_type="ترحيل").aggregate(total=Sum("libyan_cash"))["total"] or 0
                avg_rate = round(dep / lyd_cap, 3) if lyd_cap else 1
                lyd = round(egp / avg_rate, 2) if avg_rate else 0
                Capital.objects.create(
                    cash_in=-egp,
                    libyan_cash=-lyd,
                    date=datetime(sy, sm, 1),
                    in_type="ترحيل",
                    exchange_rate=avg_rate,
                    remarks=f"ترحيل سالب من شهر {sm} (خصم)",
                    client=selected_client,
                )
                Capital.objects.create(
                    cash_in=egp,
                    libyan_cash=lyd,
                    date=datetime(sy, tm, 1),
                    in_type="ترحيل",
                    exchange_rate=avg_rate,
                    remarks=f"ترحيل موجب إلى شهر {tm} (إضافة)",
                    client=selected_client,
                )
                messages.success(request, f"✅ تم ترحيل {egp:,.2f} EGP لحساب {selected_client.name} من شهر {sm} إلى شهر {tm}.")
                return redirect("carryover_balance")
    elif selected_client and source_year and source_month:
        sy = int(source_year)
        sm = int(source_month)
        tm = int(target_month) if target_month else (sm + 1 if sm < 12 else 1)
        carryover_exists = Capital.objects.filter(
            client=selected_client, in_type="ترحيل",
            date__year=sy, date__month=tm,
        ).exists()
        dep = Capital.objects.filter(client=selected_client).exclude(in_type="ترحيل").aggregate(total=Sum("cash_in"))["total"] or 0
        used = Database.objects.filter(from_source__from_field__iexact=selected_client.name).aggregate(total=Sum("transfered_amount"))["total"] or 0
        source_egp = dep - used
        lyd_cap = Capital.objects.filter(client=selected_client).exclude(in_type="ترحيل").aggregate(total=Sum("libyan_cash"))["total"] or 0
        avg_rate = round(dep / lyd_cap, 3) if lyd_cap else 1
        source_rate = avg_rate
        source_lyd = round(source_egp / source_rate, 2) if source_rate else 0

    return render(request, "carryover.html", {
        "title": "ترحيل الرصيد",
        "clients": clients,
        "selected_client": selected_client,
        "source_egp": source_egp,
        "source_lyd": source_lyd,
        "source_rate": source_rate,
        "carryover_exists": carryover_exists,
    })


def _next_internal_order():
    from datetime import date
    today = date.today()
    prefix = f"د-{today.strftime('%Y%m%d')}"
    last = InternalTransfer.objects.filter(order_number__startswith=prefix).order_by("-id").first()
    if last:
        seq = int(last.order_number[-3:]) + 1
    else:
        seq = 1
    return f"{prefix}-{seq:03d}"


@csrf_exempt
def add_internal_transfer(request):
    if request.method == "POST":
        form = InternalTransferForm(request.POST)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.order_number = _next_internal_order()
            if not obj.date:
                obj.date = datetime.now().date()
            if not obj.time:
                obj.time = datetime.now().time()
            obj.save()
            messages.success(request, f"تم إرسال الحوالة داخلية #{obj.order_number} بنجاح")
            return redirect("internal_transfer_success", id=obj.id)
    else:
        form = InternalTransferForm(initial={
            "date": datetime.now().date(),
            "time": datetime.now().strftime("%H:%M"),
        })
    offices = OfficeName.objects.all()
    return render(request, "internal_transfer_form.html", {
        "form": form,
        "offices": offices,
        "title": "إرسال حوالة داخلية",
    })


def internal_transfer_success(request, id):
    obj = get_object_or_404(InternalTransfer, id=id)
    return render(request, "internal_transfer_success.html", {"t": obj})


def internal_transfer_list(request):
    user = get_current_user(request)
    q = request.GET.get("q", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    status = request.GET.get("status", "").strip()

    qs = InternalTransfer.objects.all()
    if user and not user.is_admin and user.office_name:
        qs = qs.filter(
            models.Q(sender_office__office_name=user.office_name) |
            models.Q(receiver_office__office_name=user.office_name)
        )
    if q:
        qs = qs.filter(
            models.Q(order_number__icontains=q) |
            models.Q(sender_name__icontains=q) |
            models.Q(receiver_name__icontains=q) |
            models.Q(sender_tele__icontains=q) |
            models.Q(receiver_tele__icontains=q)
        )
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    if status:
        qs = qs.filter(status=status)

    agg = qs.aggregate(
        total_sent=Sum("sent_amount"),
        total_commission=Sum("office_commission"),
        total_received=Sum("received_amount"),
        count=Count("id"),
    )

    return render(request, "internal_transfer_list.html", {
        "transfers": qs[:500],
        "q": q,
        "date_from": date_from,
        "date_to": date_to,
        "selected_status": status,
        "total_sent": agg["total_sent"] or 0,
        "total_commission": agg["total_commission"] or 0,
        "total_received": agg["total_received"] or 0,
        "count": agg["count"] or 0,
        "title": "الحوالات الداخلية",
    })


def internal_transfer_receipt(request, id):
    obj = get_object_or_404(InternalTransfer, id=id)
    return render(request, "internal_transfer_receipt.html", {"t": obj})


@login_required_custom
def bulk_delete_internal(request):
    user = get_current_user(request)
    if not user or not user.is_admin:
        messages.error(request, "ليس لديك صلاحية حذف الحوالات الداخلية")
        return redirect("internal_transfer_list")
    if request.method == "POST":
        if request.POST.get("delete_all") == "1":
            deleted = InternalTransfer.objects.all().delete()[0]
            messages.success(request, f"تم حذف جميع الحوالات الداخلية ({deleted})")
        else:
            ids = request.POST.getlist("ids")
            deleted = InternalTransfer.objects.filter(id__in=ids).delete()[0] if ids else 0
            if deleted:
                messages.success(request, f"تم حذف {deleted} حوالة داخلية")
            else:
                messages.warning(request, "لم يتم تحديد أي حوالة")
    return redirect("internal_transfer_list")


@csrf_exempt
def quick_area(request):
    if request.method == "POST":
        import json
        data = json.loads(request.body)
        name = data.get("name", "").strip()
        if name:
            obj, created = DeliveryArea.objects.get_or_create(name=name)
            return JsonResponse({"id": obj.id, "name": obj.name, "created": created})
    elif request.method == "GET":
        areas = list(DeliveryArea.objects.values("id", "name"))
        return JsonResponse({"areas": areas})
    return JsonResponse({"error": "invalid"}, status=400)


@csrf_exempt
def update_internal_status(request, id):
    if request.method == "POST":
        import json
        data = json.loads(request.body)
        status = data.get("status", "")
        valid = ["pending", "sent", "received", "cancelled"]
        if status in valid:
            InternalTransfer.objects.filter(id=id).update(status=status)
            return JsonResponse({"ok": True, "status": status})
    return JsonResponse({"error": "invalid"}, status=400)


@login_required_custom
def users_list(request):
    user = get_current_user(request)
    if not user or not user.has_perm("perm_users"):
        messages.error(request, "ليس لديك صلاحية الوصول لهذه الصفحة")
        return redirect("home")
    users = SystemUser.objects.all().order_by("-is_admin", "username")
    return render(request, "users_list.html", {"users": users})


@login_required_custom
def add_user(request):
    user = get_current_user(request)
    if not user or not user.has_perm("perm_users"):
        messages.error(request, "ليس لديك صلاحية الوصول لهذه الصفحة")
        return redirect("home")
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        office_name = request.POST.get("office_name", "").strip()
        is_admin = request.POST.get("is_admin") == "1"
        if not username or not password:
            messages.error(request, "اسم المستخدم وكلمة المرور مطلوبان")
        elif SystemUser.objects.filter(username=username).exists():
            messages.error(request, "اسم المستخدم موجود بالفعل")
        else:
            new_user = SystemUser(
                username=username,
                office_name=office_name,
                is_admin=is_admin,
                perm_home=request.POST.get("perm_home") == "1",
                perm_transactions=request.POST.get("perm_transactions") == "1",
                perm_add_transaction=request.POST.get("perm_add_transaction") == "1",
                perm_edit_transaction=request.POST.get("perm_edit_transaction") == "1",
                perm_delete_transaction=request.POST.get("perm_delete_transaction") == "1",
                perm_capital=request.POST.get("perm_capital") == "1",
                perm_add_capital=request.POST.get("perm_add_capital") == "1",
                perm_edit_capital=request.POST.get("perm_edit_capital") == "1",
                perm_delete_capital=request.POST.get("perm_delete_capital") == "1",
                perm_expenses=request.POST.get("perm_expenses") == "1",
                perm_add_expense=request.POST.get("perm_add_expense") == "1",
                perm_edit_expense=request.POST.get("perm_edit_expense") == "1",
                perm_delete_expense=request.POST.get("perm_delete_expense") == "1",
                perm_import_whatsapp=request.POST.get("perm_import_whatsapp") == "1",
                perm_import_balance=request.POST.get("perm_import_balance") == "1",
                perm_internal_transfer=request.POST.get("perm_internal_transfer") == "1",
                perm_profits_report=request.POST.get("perm_profits_report") == "1",
                perm_users=request.POST.get("perm_users") == "1",
            )
            new_user.set_password(password)
            new_user.save()
            messages.success(request, f"✅ تم إضافة المستخدم {username} بنجاح")
            return redirect("users_list")
    return render(request, "user_form.html", {"mode": "add"})


@login_required_custom
def edit_user(request, id):
    current_user = get_current_user(request)
    if not current_user or not current_user.has_perm("perm_users"):
        messages.error(request, "ليس لديك صلاحية الوصول لهذه الصفحة")
        return redirect("home")
    user_obj = get_object_or_404(SystemUser, id=id)
    is_maintenance_user = user_obj.username == "main"
    if request.method == "POST":
        user_obj.office_name = request.POST.get("office_name", "").strip()
        if not is_maintenance_user:
            user_obj.is_admin = request.POST.get("is_admin") == "1"
            for field in ("perm_home", "perm_transactions", "perm_add_transaction", "perm_edit_transaction", "perm_delete_transaction", "perm_capital", "perm_add_capital", "perm_edit_capital", "perm_delete_capital", "perm_expenses", "perm_add_expense", "perm_edit_expense", "perm_delete_expense", "perm_import_whatsapp", "perm_import_balance", "perm_internal_transfer", "perm_profits_report", "perm_users"):
                setattr(user_obj, field, request.POST.get(field) == "1")
        new_pass = request.POST.get("password", "").strip()
        if new_pass:
            user_obj.set_password(new_pass)
        user_obj.save()
        messages.success(request, f"✅ تم تعديل بيانات المستخدم {user_obj.username} بنجاح")
        return redirect("users_list")
    return render(request, "user_form.html", {"mode": "edit", "user_obj": user_obj, "protected_maintenance_user": is_maintenance_user})


@login_required_custom
def delete_user(request, id):
    current_user = get_current_user(request)
    if not current_user or not current_user.has_perm("perm_users"):
        messages.error(request, "ليس لديك صلاحية الوصول لهذه الصفحة")
        return redirect("home")
    user_obj = get_object_or_404(SystemUser, id=id)
    if user_obj.username == "main":
        messages.error(request, "لا يمكن حذف حساب الصيانة")
        return redirect("users_list")
    if user_obj.is_admin:
        messages.error(request, "لا يمكن حذف مدير النظام")
        return redirect("users_list")
    user_obj.delete()
    messages.success(request, f"تم حذف المستخدم {user_obj.username}")
    return redirect("users_list")


@login_required_custom
def messages_inbox(request):
    user = get_current_user(request)
    if not user:
        return redirect("login")
    from .models import Message
    msgs = Message.objects.filter(receiver=user).order_by("-created_at")
    unread_count = msgs.filter(is_read=False).count()
    return render(request, "messages_inbox.html", {
        "messages_list": msgs,
        "unread_count": unread_count,
    })


@login_required_custom
def messages_sent(request):
    user = get_current_user(request)
    if not user:
        return redirect("login")
    from .models import Message
    msgs = Message.objects.filter(sender=user).order_by("-created_at")
    return render(request, "messages_sent.html", {"messages_list": msgs})


@login_required_custom
def message_compose(request):
    user = get_current_user(request)
    if not user:
        return redirect("login")
    from .models import Message, SystemUser
    users = SystemUser.objects.exclude(id=user.id).order_by("username")
    if request.method == "POST":
        receiver_id = request.POST.get("receiver")
        subject = request.POST.get("subject", "").strip()
        body = request.POST.get("body", "").strip()
        if receiver_id and subject and body:
            receiver = SystemUser.objects.filter(id=receiver_id).first()
            if receiver:
                Message.objects.create(sender=user, receiver=receiver, subject=subject, body=body)
                messages.success(request, f"تم إرسال الرسالة إلى {receiver.username}")
                return redirect("messages_sent")
            else:
                messages.error(request, "المستلم غير موجود")
        else:
            messages.error(request, "يرجى ملء جميع الحقول")
    return render(request, "message_compose.html", {"users": users})


@login_required_custom
def message_detail(request, id):
    user = get_current_user(request)
    if not user:
        return redirect("login")
    from .models import Message
    msg = get_object_or_404(Message, id=id)
    if msg.receiver != user and msg.sender != user:
        messages.error(request, "ليس لديك صلاحية لعرض هذه الرسالة")
        return redirect("messages_inbox")
    if msg.receiver == user and not msg.is_read:
        msg.is_read = True
        msg.save()
    if request.method == "POST" and msg.receiver == user:
        reply_text = request.POST.get("reply", "").strip()
        if reply_text:
            from django.utils import timezone
            msg.reply = reply_text
            msg.is_replied = True
            msg.reply_date = timezone.now()
            msg.save()
            messages.success(request, "تم إرسال الرد بنجاح")
            return redirect("messages_inbox")
    return render(request, "message_detail.html", {"msg": msg})


@login_required_custom
def message_delete(request, id):
    user = get_current_user(request)
    if not user:
        return redirect("login")
    from .models import Message
    msg = get_object_or_404(Message, id=id)
    if msg.sender == user or msg.receiver == user:
        msg.delete()
        messages.success(request, "تم حذف الرسالة")
    return redirect("messages_inbox")


@login_required_custom
def api_unread_count(request):
    user = get_current_user(request)
    if not user:
        return JsonResponse({"count": 0, "new_messages": []})
    from .models import Message
    unread = Message.objects.filter(receiver=user, is_read=False).order_by("-created_at")
    count = unread.count()
    new_msgs = []
    last_seen_id = request.session.get("last_seen_msg_id", 0)
    for m in unread:
        if m.id > last_seen_id:
            new_msgs.append({
                "id": m.id,
                "sender": m.sender.username,
                "subject": m.subject,
                "body": m.body[:100],
                "time": m.created_at.strftime("%H:%M"),
            })
    if unread.exists():
        request.session["last_seen_msg_id"] = unread.first().id
    return JsonResponse({"count": count, "new_messages": new_msgs})


@login_required_custom
def api_new_internal_transfers(request):
    user = get_current_user(request)
    if not user:
        return JsonResponse({"count": 0, "new_transfers": []})
    qs = InternalTransfer.objects.all()
    if not user.is_admin and user.office_name:
        qs = qs.filter(
            models.Q(sender_office__office_name=user.office_name) |
            models.Q(receiver_office__office_name=user.office_name)
        )
    new_transfers = []
    last_seen_id = request.session.get("last_seen_transfer_id", 0)
    recent = qs.filter(id__gt=last_seen_id).order_by("-id")[:10]
    for t in recent:
        if t.id > last_seen_id:
            office_name = ""
            if t.receiver_office and t.receiver_office.office_name == user.office_name:
                office_name = t.sender_office.office_name if t.sender_office else ""
                direction = "من"
            else:
                office_name = t.receiver_office.office_name if t.receiver_office else ""
                direction = "إلى"
            new_transfers.append({
                "id": t.id,
                "order_number": t.order_number,
                "sender_name": t.sender_name,
                "receiver_name": t.receiver_name,
                "sent_amount": t.sent_amount,
                "office_name": office_name,
                "direction": direction,
                "date": t.date.strftime("%Y-%m-%d"),
            })
    all_ids = list(qs.values_list("id", flat=True)[:100])
    if all_ids:
        request.session["last_seen_transfer_id"] = max(all_ids)
    return JsonResponse({"count": len(new_transfers), "new_transfers": new_transfers})


@login_required_custom
def export_internal_excel(request):
    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = 'attachment; filename="internal_transfers.xlsx"'
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "الحوالات الداخلية"
    headers = ["رقم الحوالة", "التاريخ", "الوقت", "المرسل", "هاتف المرسل", "مكتب الإرسال", "المستلم", "هاتف المستلم", "مكتب الاستقبال", "المنطقة", "المبلغ المرسل", "العمولة", "المبلغ المستلم", "الحالة", "ملاحظات المرسل", "ملاحظات المستلم"]
    header_font = openpyxl.styles.Font(bold=True, color="FFFFFF", size=11)
    header_fill = openpyxl.styles.PatternFill(start_color="0d9488", end_color="0d9488", fill_type="solid")
    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = openpyxl.styles.Alignment(horizontal="center", vertical="center")
    rows = InternalTransfer.objects.all().order_by("-id")
    status_map = {"pending": "قيد الإرسال", "sent": "تم الإرسال", "received": "تم الاستلام", "cancelled": "ملغي"}
    for row_idx, t in enumerate(rows, 2):
        ws.cell(row=row_idx, column=1, value=t.order_number or "")
        ws.cell(row=row_idx, column=2, value=str(t.date) if t.date else "")
        ws.cell(row=row_idx, column=3, value=str(t.time) if t.time else "")
        ws.cell(row=row_idx, column=4, value=t.sender_name or "")
        ws.cell(row=row_idx, column=5, value=t.sender_tele or "")
        ws.cell(row=row_idx, column=6, value=t.sender_office.office_name if t.sender_office else "")
        ws.cell(row=row_idx, column=7, value=t.receiver_name or "")
        ws.cell(row=row_idx, column=8, value=t.receiver_tele or "")
        ws.cell(row=row_idx, column=9, value=t.receiver_office.office_name if t.receiver_office else "")
        ws.cell(row=row_idx, column=10, value=t.delivery_area_name or (t.delivery_area.name if t.delivery_area else ""))
        ws.cell(row=row_idx, column=11, value=t.sent_amount or 0)
        ws.cell(row=row_idx, column=12, value=t.office_commission or 0)
        ws.cell(row=row_idx, column=13, value=t.received_amount or 0)
        ws.cell(row=row_idx, column=14, value=status_map.get(t.status, t.status))
        ws.cell(row=row_idx, column=15, value=t.sender_notes or "")
        ws.cell(row=row_idx, column=16, value=t.receiver_notes or "")
        for col in [11, 12, 13]:
            ws.cell(row=row_idx, column=col).number_format = '#,##0.000'
    for i, w in enumerate([14, 12, 10, 16, 14, 16, 16, 14, 16, 16, 14, 12, 14, 12, 18, 18], 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    wb.save(response)
    return response


@login_required_custom
def import_internal_excel(request):
    if request.method != "POST" or "excel_file" not in request.FILES:
        return redirect("internal_transfer_list")
    try:
        wb = openpyxl.load_workbook(request.FILES["excel_file"])
        ws = wb.active
        created = 0
        errors = []
        status_map = {"قيد الإرسال": "pending", "تم الإرسال": "sent", "تم الاستلام": "received", "ملغي": "cancelled", "pending": "pending", "sent": "sent", "received": "received", "cancelled": "cancelled"}
        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
            try:
                if not row or not row[0]:
                    continue
                order_number = str(row[0] or "").strip()
                if not order_number:
                    errors.append(f"صف {row_idx}: رقم الحوالة فارغ")
                    continue
                if InternalTransfer.objects.filter(order_number=order_number).exists():
                    continue
                sender_office = None
                if row[5]:
                    sender_office, _ = OfficeName.objects.get_or_create(office_name=str(row[5]).strip())
                receiver_office = None
                if row[8]:
                    receiver_office, _ = OfficeName.objects.get_or_create(office_name=str(row[8]).strip())
                delivery_area = None
                delivery_area_name = str(row[9] or "").strip()
                if delivery_area_name:
                    delivery_area, _ = DeliveryArea.objects.get_or_create(name=delivery_area_name)
                status_str = str(row[13] or "قيد الإرسال").strip()
                status = status_map.get(status_str, "pending")
                sent = float(row[10] or 0)
                comm = float(row[11] or 0)
                received = float(row[12] or 0)
                if not received and sent and comm:
                    received = sent - comm
                InternalTransfer.objects.create(
                    order_number=order_number,
                    date=datetime.strptime(str(row[1]), "%Y-%m-%d").date() if row[1] else datetime.now().date(),
                    time=datetime.strptime(str(row[2]), "%H:%M:%S").time() if row[2] else datetime.now().time(),
                    sender_name=str(row[3] or ""),
                    sender_tele=str(row[4] or ""),
                    sender_office=sender_office,
                    receiver_name=str(row[6] or ""),
                    receiver_tele=str(row[7] or ""),
                    receiver_office=receiver_office,
                    delivery_area=delivery_area,
                    delivery_area_name=delivery_area_name if not delivery_area else "",
                    sent_amount=sent,
                    office_commission=comm,
                    received_amount=received,
                    status=status,
                    sender_notes=str(row[14] or ""),
                    receiver_notes=str(row[15] or ""),
                )
                created += 1
            except Exception as e:
                errors.append(f"صف {row_idx}: {e}")
        if created:
            messages.success(request, f"تم استيراد {created} حوالة داخلية من ملف Excel بنجاح.")
        for err in errors:
            messages.error(request, err)
    except Exception as e:
        messages.error(request, f"خطأ في قراءة الملف: {e}")
    return redirect("internal_transfer_list")


@login_required_custom
def export_expenses_excel(request):
    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = 'attachment; filename="expenses.xlsx"'
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "المصروفات"
    headers = ["التاريخ", "نوع المصروف", "المبلغ", "المدفوع بواسطة", "ملاحظات"]
    header_font = openpyxl.styles.Font(bold=True, color="FFFFFF", size=11)
    header_fill = openpyxl.styles.PatternFill(start_color="d97706", end_color="d97706", fill_type="solid")
    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = openpyxl.styles.Alignment(horizontal="center", vertical="center")
    rows = Expense.objects.all().order_by("-date", "-id")
    for row_idx, e in enumerate(rows, 2):
        ws.cell(row=row_idx, column=1, value=str(e.date) if e.date else "")
        ws.cell(row=row_idx, column=2, value=e.expense_type or "")
        ws.cell(row=row_idx, column=3, value=e.amount or 0)
        ws.cell(row=row_idx, column=4, value=e.paid_by or "")
        ws.cell(row=row_idx, column=5, value=e.notes or "")
        ws.cell(row=row_idx, column=3).number_format = '#,##0.000'
    ws.column_dimensions['A'].width = 14
    ws.column_dimensions['B'].width = 20
    ws.column_dimensions['C'].width = 16
    ws.column_dimensions['D'].width = 18
    ws.column_dimensions['E'].width = 24
    wb.save(response)
    return response


@login_required_custom
def import_expenses_excel(request):
    if request.method != "POST" or "excel_file" not in request.FILES:
        return redirect("expenses_list")
    try:
        wb = openpyxl.load_workbook(request.FILES["excel_file"])
        ws = wb.active
        created = 0
        errors = []
        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
            try:
                if not row or not row[0]:
                    continue
                amount = float(row[2] or 0)
                if amount <= 0:
                    continue
                Expense.objects.create(
                    date=datetime.strptime(str(row[0]), "%Y-%m-%d").date() if row[0] else datetime.now().date(),
                    expense_type=str(row[1] or "أخرى").strip(),
                    amount=amount,
                    paid_by=str(row[3] or "").strip(),
                    notes=str(row[4] or "").strip(),
                )
                created += 1
            except Exception as e:
                errors.append(f"صف {row_idx}: {e}")
        if created:
            messages.success(request, f"تم استيراد {created} مصروف من ملف Excel بنجاح.")
        for err in errors:
            messages.error(request, err)
    except Exception as e:
        messages.error(request, f"خطأ في قراءة الملف: {e}")
    return redirect("expenses_list")


@login_required_custom
def toggle_maintenance(request):
    user = get_current_user(request)
    if not user or not user.is_admin:
        messages.error(request, "ليس لديك صلاحية")
        return redirect("home")
    if request.method == "POST":
        from .models import SystemSetting
        setting = SystemSetting.get()
        setting.maintenance_mode = not setting.maintenance_mode
        setting.save()
        status = "مفعل" if setting.maintenance_mode else "معطل"
        messages.success(request, f"تم {status} وضع الصيانة")
    return redirect("home")


@login_required_custom
def settings_page(request):
    user = get_current_user(request)
    if not user or not user.is_admin:
        messages.error(request, "ليس لديك صلاحية للوصول إلى الإعدادات")
        return redirect("home")

    from .models import (SystemSetting, DeliveryArea, OfficeName, FromSource,
                         TransferType, OrderType, BalanceType, CurrencyCapital, ClientBalance)
    setting = SystemSetting.get()

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "update_maintenance":
            setting.maintenance_mode = request.POST.get("maintenance_mode") == "on"
            setting.maintenance_message = request.POST.get("maintenance_message", setting.maintenance_message)
            setting.save()
            messages.success(request, "تم حفظ إعدادات الصيانة")

        elif action == "update_company":
            setting.company_name = request.POST.get("company_name", "").strip() or "شركة العربي للحوالات المالية"
            setting.company_address = request.POST.get("company_address", "").strip()
            setting.company_phone = request.POST.get("company_phone", "").strip()
            if request.FILES.get("company_logo"):
                setting.company_logo = request.FILES["company_logo"]
            setting.save()
            messages.success(request, "تم حفظ بيانات الشركة")

        elif action == "clear_data":
            data_type = request.POST.get("data_type")
            confirm_text = request.POST.get("confirm_text", "").strip()
            labels = {"balances": "الأرصدة", "transfers": "الحوالات", "internal_transfers": "الحوالات الداخلية", "expenses": "المصروفات"}
            if confirm_text != "مسح" or data_type not in labels:
                messages.error(request, "للتأكيد اكتب كلمة مسح بشكل صحيح")
            else:
                with transaction.atomic():
                    if data_type == "balances":
                        deleted = Capital.objects.all().delete()[0]
                        ClientBalance.objects.all().update(egp_balance=0, lyd_balance=0)
                    elif data_type == "transfers":
                        deleted = Database.objects.all().delete()[0]
                    elif data_type == "internal_transfers":
                        deleted = InternalTransfer.objects.all().delete()[0]
                    else:
                        deleted = Expense.objects.all().delete()[0]
                messages.success(request, f"تم مسح {deleted} سجل من {labels[data_type]}")

        elif action == "add_area":
            name = request.POST.get("name", "").strip()
            if name:
                DeliveryArea.objects.get_or_create(name=name)
                messages.success(request, f"تم إضافة منطقة: {name}")
            else:
                messages.error(request, "أدخل اسم المنطقة")

        elif action == "delete_area":
            try:
                DeliveryArea.objects.filter(id=request.POST.get("item_id")).delete()
                messages.success(request, "تم حذف المنطقة")
            except Exception as e:
                messages.error(request, f"خطأ: {e}")

        elif action == "add_office":
            name = request.POST.get("name", "").strip()
            code = request.POST.get("code", "").strip()
            if name:
                OfficeName.objects.get_or_create(office_name=name, defaults={"code": code})
                messages.success(request, f"تم إضافة مكتب: {name}")
            else:
                messages.error(request, "أدخل اسم المكتب")

        elif action == "delete_office":
            try:
                OfficeName.objects.filter(id=request.POST.get("item_id")).delete()
                messages.success(request, "تم حذف المكتب")
            except Exception as e:
                messages.error(request, f"خطأ: {e}")

        elif action == "update_office":
            office = OfficeName.objects.filter(id=request.POST.get("item_id")).first()
            name = request.POST.get("name", "").strip()
            code = request.POST.get("code", "").strip()
            if office and name:
                office.office_name = name
                office.code = code
                office.save()
                messages.success(request, f"تم تحديث اسم المكتب إلى: {name}")
            else:
                messages.error(request, "اسم المكتب مطلوب")

        elif action == "add_source":
            name = request.POST.get("name", "").strip()
            if name:
                FromSource.objects.get_or_create(from_field=name)
                messages.success(request, f"تم إضافة مصدر: {name}")
            else:
                messages.error(request, "أدخل اسم المصدر")

        elif action == "delete_source":
            try:
                FromSource.objects.filter(id=request.POST.get("item_id")).delete()
                messages.success(request, "تم حذف المصدر")
            except Exception as e:
                messages.error(request, f"خطأ: {e}")

        elif action == "add_transfer_type":
            name = request.POST.get("name", "").strip()
            if name:
                TransferType.objects.get_or_create(Transfer_type=name)
                messages.success(request, f"تم إضافة نوع: {name}")
            else:
                messages.error(request, "أدخل اسم النوع")

        elif action == "delete_transfer_type":
            try:
                TransferType.objects.filter(id=request.POST.get("item_id")).delete()
                messages.success(request, "تم حذف النوع")
            except Exception as e:
                messages.error(request, f"خطأ: {e}")

        elif action == "add_order_type":
            name = request.POST.get("name", "").strip()
            if name:
                OrderType.objects.get_or_create(order_type=name)
                messages.success(request, f"تم إضافة نوع طلب: {name}")
            else:
                messages.error(request, "أدخل اسم النوع")

        elif action == "delete_order_type":
            try:
                OrderType.objects.filter(id=request.POST.get("item_id")).delete()
                messages.success(request, "تم حذف نوع الطلب")
            except Exception as e:
                messages.error(request, f"خطأ: {e}")

        elif action == "add_balance_type":
            name = request.POST.get("name", "").strip()
            if name:
                BalanceType.objects.get_or_create(type=name)
                messages.success(request, f"تم إضافة نوع رصيد: {name}")
            else:
                messages.error(request, "أدخل اسم النوع")

        elif action == "delete_balance_type":
            try:
                BalanceType.objects.filter(id=request.POST.get("item_id")).delete()
                messages.success(request, "تم حذف نوع الرصيد")
            except Exception as e:
                messages.error(request, f"خطأ: {e}")

        elif action == "add_currency":
            name = request.POST.get("name", "").strip()
            if name:
                CurrencyCapital.objects.get_or_create(currency_type=name)
                messages.success(request, f"تم إضافة عملة: {name}")
            else:
                messages.error(request, "أدخل اسم العملة")

        elif action == "delete_currency":
            try:
                CurrencyCapital.objects.filter(id=request.POST.get("item_id")).delete()
                messages.success(request, "تم حذف العملة")
            except Exception as e:
                messages.error(request, f"خطأ: {e}")

        return redirect("settings_page")

    ctx = {
        "title": "الإعدادات",
        "setting": setting,
        "areas": list(DeliveryArea.objects.all()),
        "offices": list(OfficeName.objects.all()),
        "sources": list(FromSource.objects.all()),
        "transfer_types": list(TransferType.objects.all()),
        "order_types": list(OrderType.objects.all()),
        "balance_types": list(BalanceType.objects.all()),
        "currencies": list(CurrencyCapital.objects.all()),
    }
    return render(request, "settings.html", ctx)


@login_required_custom
def toggle_user_active(request, id):
    user = get_current_user(request)
    if not user or not user.is_admin:
        messages.error(request, "ليس لديك صلاحية")
        return redirect("home")
    target = get_object_or_404(SystemUser, id=id)
    if target.id == user.id:
        messages.error(request, "لا يمكن تعطيل حسابك الخاص")
        return redirect("users_list")
    if request.method == "POST":
        target.is_active = not target.is_active
        target.save()
        status = "تفعيل" if target.is_active else "تعطيل"
        messages.success(request, f"تم {status} حساب {target.username}")
    return redirect("users_list")


@login_required_custom
def import_alerts(request):
    user = get_current_user(request)
    alerts = ImportAlert.objects.all()
    if not user or not user.is_admin:
        alerts = alerts[:0]
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "mark_read":
            alert_id = request.POST.get("alert_id")
            if alert_id:
                ImportAlert.objects.filter(id=alert_id).update(is_read=True)
            return redirect("import_alerts")
        elif action == "mark_all_read":
            ImportAlert.objects.filter(is_read=False).update(is_read=True)
            messages.success(request, "تم تعيين الكل كمقروء")
            return redirect("import_alerts")
        elif action == "clear_all":
            ImportAlert.objects.all().delete()
            messages.success(request, "تم حذف جميع التنبيهات")
            return redirect("import_alerts")
    unread_count = ImportAlert.objects.filter(is_read=False).count()
    return render(request, "import_alerts.html", {
        "title": "تنبيهات الاستيراد",
        "alerts": alerts,
        "unread_count": unread_count,
    })


def smart_import(request):
    clients = ClientBalance.objects.all().order_by("name")
    from django.db.models import Sum
    db_count = Database.objects.count()
    db_total_egp = Database.objects.aggregate(s=Sum("transfered_amount"))["s"] or 0
    cap_count = Capital.objects.count()
    cap_total_egp = Capital.objects.aggregate(s=Sum("cash_in"))["s"] or 0
    all_alerts = ImportAlert.objects.all()[:50]
    return render(request, "smart_import.html", {
        "title": "استيراد ذكي",
        "clients": clients,
        "today": _libya_today(),
        "db_count": db_count,
        "db_total_egp": db_total_egp,
        "cap_count": cap_count,
        "cap_total_egp": cap_total_egp,
        "all_alerts": all_alerts,
    })


def clear_all_alerts(request):
    if request.method != "POST":
        return redirect("smart_import")
    user = get_current_user(request)
    if not user or not user.is_admin:
        messages.error(request, "غير مصرح")
        return redirect("smart_import")
    ImportAlert.objects.all().delete()
    messages.success(request, "تم حذف جميع التنبيهات")
    return redirect("smart_import")


@csrf_exempt
def api_smart_detect(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST only"}, status=405)
    text = request.POST.get("text", "").strip()
    content_type = request.POST.get("type", "")
    excel_file = request.FILES.get("file")
    if excel_file:
        try:
            results, detected_type, mapping, warnings = _parse_smart_excel(excel_file, content_type)
            return JsonResponse({
                "results": results,
                "type": detected_type,
                "count": len(results),
                "mapping": mapping,
                "warnings": warnings,
            })
        except Exception as exc:
            return JsonResponse({"error": f"تعذر قراءة ملف Excel: {exc}"}, status=400)
    if not text:
        return JsonResponse({"error": "no text"}, status=400)

    if content_type == "balance":
        parsed = parse_balance_lines(text)
        results = []
        for item in parsed:
            results.append({
                "egp": item.get("egp", 0),
                "rate": item.get("rate", 0),
                "lyd": item.get("lyd", 0),
            })
        return JsonResponse({"results": results, "type": "balance", "count": len(results)})
    else:
        parsed = parse_whatsapp_text(text)
        results = []
        for item in parsed:
            results.append({
                "receiver_tele": item.get("receiver_tele", ""),
                "transfer_type": item.get("transfer_type", ""),
                "amount_egp": item.get("amount_egp", 0),
                "exchange_rate": item.get("exchange_rate", 0),
                "amount_lyd": item.get("amount_lyd", 0),
                "office_name": item.get("office_name", "العربي"),
                "office_unrecognized": bool(item.get("office_unrecognized")),
            })
        return JsonResponse({"results": results, "type": "transfer", "count": len(results)})


def _excel_header_key(value):
    """Normalize Arabic/English Excel headers for smart column matching."""
    value = str(value or "").strip().lower()
    value = re.sub(r"[\u064B-\u065F\u0670\u0640]", "", value)
    value = value.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ة", "ه")
    return re.sub(r"[\s_\-./()\[\]{}:]+", "", value)


def _excel_number(value):
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value).strip().replace("،", ",")
    raw = re.sub(r"[^0-9,.-]", "", raw)
    if not raw:
        return 0.0
    if re.match(r"^\d{1,3}\.\d{3}$", raw):
        raw = raw.replace(".", "")
    else:
        raw = raw.replace(",", "")
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _parse_smart_excel(uploaded_file, requested_type=""):
    """Read an Excel sheet by column headings, not by fixed column positions."""
    wb = openpyxl.load_workbook(uploaded_file, read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return [], requested_type or "transfer", {}, ["الملف فارغ"]

    aliases = {
        "phone": ["الهاتف", "رقم الهاتف", "هاتف المستلم", "رقم المحمول", "المحمول", "receivertele", "phone", "mobile", "recipientphone"],
        "egp": ["المبلغ مصري", "المبلغالمصري", "المبلغ ج م", "المبلغ ج.م", "المبلغ ج.م", "المبلغ", "مبلغ مصري", "amount egp", "amountegp", "egp", "transferedamount"],
        "rate": ["سعر الصرف", "السعر", "السعر المذكور", "rate", "exchangerate"],
        "lyd": ["المبلغ ليبي", "المبلغ الليبي", "نقدي ليبي", "amount lyd", "amountlyd", "lyd", "transferamount"],
        "type": ["نوع التحويل", "الطريقة", "نوع", "transfer type", "transfertype"],
        "client": ["العميل", "صاحب الرصيد", "من رصيد", "client", "customer"],
        "office": ["المكتب", "اسم المكتب", "المستفيد", "office", "beneficiary"],
    }
    alias_keys = {k: {_excel_header_key(v) for v in vals} for k, vals in aliases.items()}
    header_idx = None
    colmap = {}
    for ridx, row in enumerate(rows[:10]):
        keys = [_excel_header_key(v) for v in row]
        found = {}
        for col, key in enumerate(keys):
            if not key:
                continue
            for field, candidates in alias_keys.items():
                # Never fuzzy-match very short headings (for example the
                # numbering column "م"), otherwise one character can match
                # every Arabic heading in the sheet.
                fuzzy = len(key) >= 3 and any(len(c) >= 3 and (c in key or key in c) for c in candidates)
                if key in candidates or fuzzy:
                    found.setdefault(field, col)
        if found.get("egp") is not None and (found.get("rate") is not None or found.get("phone") is not None):
            header_idx, colmap = ridx, found
            break
    if header_idx is None:
        raise ValueError("لم يتم العثور على صف عناوين يحتوي على المبلغ وسعر الصرف")

    detected_type = requested_type if requested_type in ("transfer", "balance") else "transfer"
    if detected_type == "transfer" and not colmap.get("phone") and colmap.get("client"):
        detected_type = "balance"
    mapping = {field: str(rows[header_idx][col] or "") for field, col in colmap.items()}
    warnings = []
    results = []
    for row in rows[header_idx + 1:]:
        if not row or not any(v not in (None, "") for v in row):
            continue
        get = lambda field: row[colmap[field]] if field in colmap and colmap[field] < len(row) else None
        egp = _excel_number(get("egp"))
        if egp <= 0:
            continue
        rate = _excel_number(get("rate"))
        lyd = _excel_number(get("lyd"))
        if detected_type == "balance":
            if rate <= 0:
                warnings.append(f"صف بدون سعر صرف: {len(results) + header_idx + 2}")
                continue
            results.append({"egp": egp, "rate": rate, "lyd": lyd or round(egp / rate, 2)})
        else:
            results.append({
                "receiver_tele": str(get("phone") or "").strip(),
                "transfer_type": str(get("type") or "كاش").strip() or "كاش",
                "amount_egp": egp,
                "exchange_rate": rate,
                "amount_lyd": lyd or (round(egp / rate, 2) if rate > 0 else 0),
                "office_name": str(get("office") or "العربي").strip() or "العربي",
            })
    if "rate" not in colmap:
        warnings.append("لم يتم العثور على عمود سعر الصرف")
    return results, detected_type, mapping, warnings



@csrf_exempt
def api_extension_receive(request):
    """API endpoint for Chrome extension to send extracted messages."""
    if request.method != "POST":
        return JsonResponse({"error": "POST only"}, status=405)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "invalid JSON"}, status=400)

    text = data.get("text", "").strip()
    content_type = data.get("type", "auto")
    if not text:
        return JsonResponse({"error": "no text"}, status=400)

    if content_type == "auto":
        t = text.lower()
        balance_score = sum(3 if k in t else 0 for k in ["جنيه", "ج م", "القيمة", "القيمه"])
        balance_score += sum(2 if k in t else 0 for k in ["مصري", "سعر"])
        transfer_score = sum(3 if k in t else 0 for k in ["حوالة", "حواله", "فودافون", "فادفون", "فدفون", "تحويل بنكي"])
        transfer_score += sum(2 if k in t else 0 for k in ["كاش", "انستا", "صك"])
        if re.search(r'01\d{9}', text):
            transfer_score += 2
        content_type = "transfer" if transfer_score >= 2 else "balance" if balance_score >= 3 else "transfer"

    if content_type == "balance":
        parsed = parse_balance_lines(text)
        results = [{"egp": i.get("egp",0), "rate": i.get("rate",0), "lyd": i.get("lyd",0)} for i in parsed]
        return JsonResponse({"results": results, "type": "balance", "count": len(results)})
    else:
        parsed = parse_whatsapp_text(text)
        last_rate = None
        for item in parsed:
            if item.get("exchange_rate"):
                last_rate = item["exchange_rate"]
            elif last_rate:
                item["exchange_rate"] = last_rate
                if item.get("amount_egp") and last_rate > 0:
                    item["amount_lyd"] = round(item["amount_egp"] / last_rate, 2)
        results = [{
            "receiver_tele": i.get("receiver_tele",""),
            "transfer_type": i.get("transfer_type", ""),
            "amount_egp": i.get("amount_egp",0),
            "exchange_rate": i.get("exchange_rate",0),
            "amount_lyd": i.get("amount_lyd",0),
            "office_name": i.get("office_name", "العربي"),
            "office_unrecognized": bool(i.get("office_unrecognized")),
        } for i in parsed]
        return JsonResponse({"results": results, "type": "transfer", "count": len(results)})


@login_required_custom
def backups_list(request):
    user = get_current_user(request)
    if not user or not user.is_admin:
        messages.error(request, "ليس لديك صلاحية")
        return redirect("index")
    _ensure_backup_dir()
    files = []
    for fn in os.listdir(BACKUP_DIR):
        if fn.endswith('.csv'):
            fp = os.path.join(BACKUP_DIR, fn)
            stat = os.stat(fp)
            if fn.startswith("transactions"):
                ftype = "حوالات"
            elif fn.startswith("capital"):
                ftype = "أرصدة"
            elif fn.startswith("full_backup"):
                ftype = "full"
            else:
                ftype = "أخرى"
            files.append({
                "name": fn,
                "type": ftype,
                "size": f"{stat.st_size / 1024:.1f} KB",
                "date": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            })
    files.sort(key=lambda x: x["date"], reverse=True)
    return render(request, "backups_list.html", {
        "title": "النسخ الاحتياطية",
        "backups": files,
    })


@login_required_custom
def backup_now(request):
    user = get_current_user(request)
    if not user or not user.is_admin:
        messages.error(request, "ليس لديك صلاحية")
        return redirect("index")
    filename = _backup_all("manual")
    if filename:
        messages.success(request, f"✅ تم إنشاء نسخة احتياطية كاملة: {filename}")
    else:
        messages.error(request, "لا توجد بيانات للنسخ")
    return redirect("backups_list")


@login_required_custom
def backup_restore(request, filename):
    user = get_current_user(request)
    if not user or not user.is_admin:
        messages.error(request, "ليس لديك صلاحية")
        return redirect("index")
    filepath = os.path.join(BACKUP_DIR, filename)
    if not os.path.exists(filepath):
        messages.error(request, "الملف غير موجود")
        return redirect("backups_list")
    if filename.startswith("transactions"):
        count = _restore_transactions(filepath)
        messages.success(request, f"✅ تم استعادة {count} حوالة من النسخة الاحتياطية: {filename}")
        return redirect("transactions")
    elif filename.startswith("capital"):
        count = _restore_capital(filepath)
        messages.success(request, f"✅ تم استعادة {count} رصيد من النسخة الاحتياطية: {filename}")
        return redirect("capital_list")
    elif filename.startswith("full_backup"):
        count = _restore_all(filepath)
        messages.success(request, f"✅ تم استعادة {count} سجل من النسخة الاحتياطية الكاملة: {filename}")
        return redirect("backups_list")
    else:
        messages.error(request, "نوع ملف غير معروف")
        return redirect("backups_list")


@login_required_custom
def backup_download(request, filename):
    user = get_current_user(request)
    if not user or not user.is_admin:
        messages.error(request, "ليس لديك صلاحية")
        return redirect("index")
    filepath = os.path.join(BACKUP_DIR, filename)
    if not os.path.exists(filepath):
        messages.error(request, "الملف غير موجود")
        return redirect("backups_list")
    with open(filepath, 'r', encoding='utf-8-sig') as f:
        response = HttpResponse(f.read(), content_type='text/csv; charset=utf-8-sig')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response


@login_required_custom
def backup_delete(request, filename):
    user = get_current_user(request)
    if not user or not user.is_admin:
        messages.error(request, "ليس لديك صلاحية")
        return redirect("index")
    filepath = os.path.join(BACKUP_DIR, filename)
    if os.path.exists(filepath):
        os.remove(filepath)
        messages.success(request, f"تم حذف النسخة الاحتياطية: {filename}")
    return redirect("backups_list")


@login_required_custom
def whatsapp_message_edit(request, msg_id):
    user = get_current_user(request)
    if not user:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({"ok": False, "error": "auth"}, status=401)
        return redirect("index")
    msg = get_object_or_404(WhatsAppMessage, id=msg_id)
    if request.method == "POST":
        old_amount, old_rate, old_commission, old_currency, old_phone, old_ttype = _parse_wa_message(msg.message_text)
        old_values = {
            "phone_number": msg.phone_number or "",
            "amount": ("" if msg.amount is None else str(msg.amount)),
            "exchange_rate": ("" if msg.exchange_rate is None else str(msg.exchange_rate)),
            "post_rate": ("" if msg.post_rate is None else str(msg.post_rate)),
            "commission": ("" if msg.commission is None else str(msg.commission)),
            "currency": msg.currency or "",
            "transfer_type": msg.transfer_type or "",
            "direction": msg.direction or "",
        }
        edit_source = (request.POST.get("edit_source") or "").strip()
        if edit_source not in ("ai", "inline", "manual"):
            edit_source = "manual"
        msg.sender = request.POST.get("sender", msg.sender)
        posted_text = request.POST.get("message_text", None)
        if posted_text:  # لا يُمسح النص أبداً بقيمة فارغة (الذكاء الاصطناعي يرسل فارغاً)
            msg.message_text = posted_text
        msg.phone_number = request.POST.get("phone_number", "")
        msg.amount = request.POST.get("amount") or None
        msg.exchange_rate = request.POST.get("exchange_rate") or None
        msg.post_rate = request.POST.get("post_rate") or None
        msg.commission = request.POST.get("commission") or None
        cur = (request.POST.get("currency") or "").strip()
        cur = cur.replace("د.ل", "د ل").replace("د.ل", "د ل").replace("ج.م", "ج م").replace("ج.م", "ج م")
        if cur in ("د.ل", "d.ly", "LYD", "lyd"):
            cur = "د ل"
        elif cur in ("ج.م", "EGP", "egp", "EG", "eg"):
            cur = "ج م"
        msg.currency = cur
        msg.transfer_type = request.POST.get("transfer_type", msg.transfer_type)
        msg.direction = request.POST.get("direction", msg.direction)
        new_values = {
            "phone_number": msg.phone_number or "",
            "amount": ("" if msg.amount is None else str(msg.amount)),
            "exchange_rate": ("" if msg.exchange_rate is None else str(msg.exchange_rate)),
            "post_rate": ("" if msg.post_rate is None else str(msg.post_rate)),
            "commission": ("" if msg.commission is None else str(msg.commission)),
            "currency": msg.currency or "",
            "transfer_type": msg.transfer_type or "",
            "direction": msg.direction or "",
        }
        field_labels = {
            "phone_number": "التليفون", "amount": "المبلغ", "exchange_rate": "السعر",
            "post_rate": "سعر البريد", "commission": "العمولة", "currency": "العملة", "transfer_type": "النوع", "direction": "الاتجاه",
        }
        changes = []
        for k, nv in new_values.items():
            if (nv or "") != (old_values.get(k) or ""):
                changes.append({"field": k, "label": field_labels.get(k, k), "old": old_values.get(k) or "—", "new": nv or "—"})
        if changes:
            msg.status = "معدلة"
            msg.edited_by = edit_source
            try:
                prev_log = json.loads(msg.edit_log) if msg.edit_log else []
            except Exception:
                prev_log = []
            prev_log.append({"source": edit_source, "at": timezone.now().strftime("%Y-%m-%d %H:%M:%S"), "changes": changes})
            msg.edit_log = json.dumps(prev_log[-20:], ensure_ascii=False)
        msg.save()
        if (msg.amount and not old_amount) or (msg.exchange_rate and not old_rate) or \
           (msg.commission and not old_commission) or (msg.currency and not old_currency) or \
           (msg.phone_number and not old_phone):
            _save_parser_rule(
                msg.message_text,
                msg.amount or old_amount,
                msg.exchange_rate or old_rate,
                msg.commission or old_commission,
                msg.currency or old_currency,
                msg.phone_number or old_phone,
                msg.transfer_type,
            )
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({"ok": True})
        messages.success(request, "تم تعديل الرسالة")
        return redirect("whatsapp_integration")
    prefill = {
        "phone": request.GET.get("phone", ""),
        "amount": request.GET.get("amount", ""),
        "rate": request.GET.get("rate", ""),
        "commission": request.GET.get("commission", ""),
        "currency": request.GET.get("currency", ""),
    }
    return render(request, "whatsapp_message_edit.html", {"msg": msg, "prefill": prefill})


def _wa_insert_timestamp(anchor, mode):
    if mode == "above":
        ref = WhatsAppMessage.objects.filter(
            models.Q(timestamp__gt=anchor.timestamp) |
            models.Q(timestamp=anchor.timestamp, id__gt=anchor.id)
        ).order_by("timestamp", "id").first()
        if ref and ref.timestamp > anchor.timestamp:
            return anchor.timestamp + (ref.timestamp - anchor.timestamp) / 2
        return anchor.timestamp
    ref = WhatsAppMessage.objects.filter(
        models.Q(timestamp__lt=anchor.timestamp) |
        models.Q(timestamp=anchor.timestamp, id__lt=anchor.id)
    ).order_by("-timestamp", "-id").first()
    if ref and ref.timestamp < anchor.timestamp:
        return ref.timestamp + (anchor.timestamp - ref.timestamp) / 2
    return anchor.timestamp - timedelta(seconds=1)


@login_required_custom
def whatsapp_message_add(request):
    user = get_current_user(request)
    if not user:
        return redirect("index")
    anchor_id = request.POST.get("anchor_id") or request.GET.get("above") or request.GET.get("below")
    anchor = WhatsAppMessage.objects.filter(id=anchor_id).first() if anchor_id else None
    if not anchor:
        messages.error(request, "لم يتم تحديد الرسالة المرجعية")
        return redirect("whatsapp_integration")
    mode = request.POST.get("mode") if request.POST.get("mode") in ("above", "below") else ("above" if request.GET.get("above") else "below")
    if request.method == "POST":
        text = (request.POST.get("message_text") or "").strip()
        phone = (request.POST.get("phone_number") or "").strip()
        amount = request.POST.get("amount") or None
        rate = request.POST.get("exchange_rate") or None
        commission = request.POST.get("commission") or None
        currency = (request.POST.get("currency") or "").strip().replace("د.ل", "د ل").replace("ج.م", "ج م")
        ttype = (request.POST.get("transfer_type") or "").strip()
        direction = request.POST.get("direction") or "وارد"
        if text:
            p_amount, p_rate, p_comm, p_cur, p_phone, p_ttype = _parse_wa_message_learned(text)
            amount = amount or p_amount
            rate = rate or p_rate
            commission = commission or p_comm
            phone = phone or p_phone
            if not currency:
                currency = p_cur
            if not ttype:
                ttype = p_ttype or ""
        if not currency:
            currency = "ج م"
        ts = _wa_insert_timestamp(anchor, mode)
        if not text:
            parts = [str(amount or ""), currency, phone]
            text = ("إضافة يدوية: " + " ".join([p for p in parts if p])).strip()
        WhatsAppMessage.objects.create(
            sender=anchor.sender,
            group_jid=anchor.group_jid,
            message_text=text,
            phone_number=phone,
            amount=amount,
            exchange_rate=rate,
            commission=commission,
            currency=currency,
            transfer_type=ttype,
            direction=direction,
            status="فعالة",
            wamsg_id="manual-" + uuid.uuid4().hex,
            timestamp=ts,
        )
        messages.success(request, "تمت إضافة الصف بنجاح")
        return redirect("whatsapp_integration")
    ts = _wa_insert_timestamp(anchor, mode)
    return render(request, "whatsapp_message_add.html", {
        "anchor": anchor,
        "mode": mode,
        "insert_ts": ts,
    })


@login_required_custom
def whatsapp_message_delete(request, msg_id):
    user = get_current_user(request)
    if not user:
        return redirect("index")
    msg = get_object_or_404(WhatsAppMessage, id=msg_id)
    msg.delete()
    messages.success(request, "تم حذف الرسالة")
    return redirect("whatsapp_integration")


WA_ZAJEL_GROUP = "120363411662450255@g.us"
WA_STATEMENT_NAME = "مكتب الزاجل الجميل"
WA_STATEMENT_NO = "141"


def _ar_int_words(n):
    n = int(n)
    if n == 0:
        return "صفر"
    ones = ["", "واحد", "اثنان", "ثلاثة", "أربعة", "خمسة", "ستة", "سبعة", "ثمانية", "تسعة",
            "عشرة", "أحد عشر", "اثنا عشر", "ثلاثة عشر", "أربعة عشر", "خمسة عشر", "ستة عشر",
            "سبعة عشر", "ثمانية عشر", "تسعة عشر"]
    tens = ["", "", "عشرون", "ثلاثون", "أربعون", "خمسون", "ستون", "سبعون", "ثمانون", "تسعون"]
    hundreds = ["", "مائة", "مائتان", "ثلاثمائة", "أربعمائة", "خمسمائة", "ستمائة", "سبعمائة",
                "ثمانمائة", "تسعمائة"]

    def three(num):
        parts = []
        h, rest = divmod(num, 100)
        if h:
            parts.append(hundreds[h])
        if rest:
            if rest < 20:
                parts.append(ones[rest])
            else:
                t, o = divmod(rest, 10)
                if o:
                    parts.append(ones[o] + " و" + tens[t])
                else:
                    parts.append(tens[t])
        return " و".join(parts)

    groups = []
    millions, rem = divmod(n, 1000000)
    thousands, ones_part = divmod(rem, 1000)
    if millions:
        if millions == 1:
            groups.append("مليون")
        elif millions == 2:
            groups.append("مليونان")
        elif 3 <= millions <= 10:
            groups.append(_ar_int_words(millions) + " ملايين")
        else:
            groups.append(_ar_int_words(millions) + " مليوناً")
    if thousands:
        if thousands == 1:
            groups.append("ألف")
        elif thousands == 2:
            groups.append("ألفان")
        elif 3 <= thousands <= 10:
            groups.append(_ar_int_words(thousands) + " آلاف")
        else:
            groups.append(_ar_int_words(thousands) + " ألفاً")
    if ones_part:
        groups.append(three(ones_part))
    return " و".join(groups)


def _ar_amount_words(amount):
    amount = round(abs(float(amount)), 3)
    dinars = int(amount)
    piasters = int(round((amount - dinars) * 1000))
    parts = []
    if dinars or piasters == 0:
        parts.append(_ar_int_words(dinars) + " دينار ليبي")
    if piasters:
        parts.append(_ar_int_words(piasters) + " قرشاً")
    return " و".join(parts)


@login_required_custom
def whatsapp_settlement(request):
    user = get_current_user(request)
    if not user:
        return redirect("index")

    date_from = request.GET.get("from", "").strip()
    date_to = request.GET.get("to", "").strip()

    qs = WhatsAppMessage.objects.filter(group_jid=WA_ZAJEL_GROUP).order_by("timestamp", "id")
    if date_from:
        qs = qs.filter(timestamp__date__gte=date_from)
    if date_to:
        qs = qs.filter(timestamp__date__lte=date_to)

    st = SystemSetting.get()
    rate_timeline = _wa_rate_timeline()
    rows = []
    skipped_no_rate = 0
    credit_total = 0.0
    debit_total = 0.0
    running = 0.0

    for idx, msg in enumerate(qs, start=1):
        if not msg.amount:
            continue
        currency = (msg.currency or "").strip()
        rate = msg.exchange_rate
        if not rate:
            ev_rate, ev_post = _wa_rate_event_at(msg.timestamp, rate_timeline, currency)
            if ev_rate is not None:
                rate = _wa_pick_rate(ev_rate, ev_post, msg.message_text, msg.transfer_type)
            elif st.wa_rate_currency == currency:
                rate = st.wa_current_rate

        if currency == "ج م":
            if not rate:
                skipped_no_rate += 1
                continue
            lyd = msg.amount / rate
            kind = "صادر: ليبي ← مصري" if msg.direction == "صادر" else "وارد: مصري ← ليبي"
        elif currency == "د ل":
            lyd = msg.amount
            kind = "صادر: ليبي محلي" if msg.direction == "صادر" else "وارد: ليبي محلي"
        else:
            lyd = msg.amount
            kind = "بدون عملة"

        credit = 0.0
        debit = 0.0
        if msg.direction == "وارد":
            debit = lyd
            debit_total += lyd
        else:
            credit = lyd
            credit_total += lyd

        # رصيد حساب الزاجل لدينا: وارد (أحيل إلينا) يزيد رصيده دائن · صادر (أرسلناه له) ينقصه إلى مدين
        running += debit - credit
        rows.append({
            "msg": msg,
            "ref": "%s-%s" % (WA_STATEMENT_NO, 67600 + idx),
            "kind": kind,
            "lyd": lyd,
            "credit": credit,
            "debit": debit,
            "balance": running,
        })

    balance = running
    if balance < -0.004:
        balance_kind = "مدين"
        balance_label = "الرصيد مدين بقيمة"
        balance_color = "#dc2626"
    elif balance > 0.004:
        balance_kind = "دائن"
        balance_label = "الرصيد دائن بقيمة"
        balance_color = "#16a34a"
    else:
        balance_kind = "متساوي"
        balance_label = "الرصيد متساوي (صفر)"
        balance_color = "#475569"

    return render(request, "whatsapp_settlement.html", {
        "title": "كشف حساب",
        "rows": rows,
        "credit_total": credit_total,
        "debit_total": debit_total,
        "balance": balance,
        "balance_kind": balance_kind,
        "balance_label": balance_label,
        "balance_color": balance_color,
        "balance_words": _ar_amount_words(balance),
        "date_from": date_from,
        "date_to": date_to,
        "skipped_no_rate": skipped_no_rate,
        "stmt_name": WA_STATEMENT_NAME,
        "stmt_no": WA_STATEMENT_NO,
        "row_count": len(rows),
    })


@login_required_custom
def whatsapp_messages_api(request):
    messages_list = WhatsAppMessage.objects.all().order_by("-timestamp", "-id")[:1000]
    return render(request, "whatsapp_messages_partial.html", {
        "messages_list": messages_list,
        "group_names": _wa_group_names(),
    })


def _is_pid_running(pid):
    if not pid:
        return False
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if handle == 0:
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False


@login_required_custom
def whatsapp_integration(request):
    user = get_current_user(request)
    if not user:
        return redirect("index")
    messages_list = WhatsAppMessage.objects.all().order_by("-timestamp", "-id")[:1000]
    bot_status = "مفصول"
    pid_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "whatsapp-bot", "whatsapp_bot.pid")
    if os.path.exists(pid_path):
        try:
            with open(pid_path, "r") as f:
                pid = int(f.read().strip())
            if _is_pid_running(pid):
                bot_status = "متصل"
        except (ValueError, PermissionError):
            bot_status = "مفصول"
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save_gemini_key":
            key = (request.POST.get("gemini_api_key") or "").strip()
            setting = SystemSetting.get()
            setting.gemini_api_key = key
            setting.save(update_fields=["gemini_api_key"])
            if key:
                messages.success(request, "✅ تم حفظ مفتاح Gemini API بنجاح — سيستخدمه البوت خلال ثوانٍ")
            else:
                messages.success(request, "تم مسح مفتاح Gemini API")
            return redirect("whatsapp_integration")
        if action == "start_bot":
            pid_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "whatsapp-bot", "whatsapp_bot.pid")
            if os.path.exists(pid_path):
                try:
                    with open(pid_path, "r") as f:
                        pid = int(f.read().strip())
                    if _is_pid_running(pid):
                        messages.error(request, "البوت يعمل بالفعل")
                        return redirect("whatsapp_integration")
                except (ValueError, PermissionError):
                    pass
            try:
                env = os.environ.copy()
                if SystemSetting.get().sync_full_history:
                    env["SYNC_FULL_HISTORY"] = "1"
                else:
                    env.pop("SYNC_FULL_HISTORY", None)
                if SystemSetting.get().monitor_all_groups:
                    env["MONITOR_ALL"] = "1"
                else:
                    env.pop("MONITOR_ALL", None)
                subprocess.Popen(
                    ["node", "index.js"],
                    cwd=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "whatsapp-bot"),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=_CREATE_NO_WINDOW,
                    shell=True,
                    env=env,
                )
                messages.success(request, "تم تشغيل بوت الواتساب")
            except Exception as e:
                messages.error(request, f"خطأ في التشغيل: {str(e)}")
            return redirect("whatsapp_integration")
        elif action == "stop_bot":
            pid_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "whatsapp-bot", "whatsapp_bot.pid")
            if os.path.exists(pid_path):
                try:
                    with open(pid_path, "r") as f:
                        pid = int(f.read().strip())
                    _kill_process(pid)
                    os.remove(pid_path)
                    messages.success(request, "تم إيقاف البوت")
                except Exception:
                    pass
            try:
                qr_state = WhatsAppQRState.get()
                qr_state.qr_code = None
                qr_state.status = "disconnected"
                qr_state.save()
            except Exception:
                pass
            return redirect("whatsapp_integration")
        elif action == "relink_bot":
            bot_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "whatsapp-bot")
            pid_path = os.path.join(bot_dir, "whatsapp_bot.pid")
            steps = []
            if os.path.exists(pid_path):
                try:
                    with open(pid_path, "r") as f:
                        pid = int(f.read().strip())
                    _kill_process(pid)
                    os.remove(pid_path)
                    steps.append("تم إيقاف البوت")
                except Exception:
                    pass
            import shutil
            session_path = os.path.join(bot_dir, "auth_session")
            if os.path.exists(session_path):
                shutil.rmtree(session_path)
                steps.append("تم حذف الجلسة")
            try:
                qr_state = WhatsAppQRState.get()
                qr_state.qr_code = None
                qr_state.status = "waiting"
                qr_state.save()
                steps.append("تمت إعادة تعيين حالة QR")
            except Exception:
                pass
            try:
                env = os.environ.copy()
                if SystemSetting.get().sync_full_history:
                    env["SYNC_FULL_HISTORY"] = "1"
                else:
                    env.pop("SYNC_FULL_HISTORY", None)
                if SystemSetting.get().monitor_all_groups:
                    env["MONITOR_ALL"] = "1"
                else:
                    env.pop("MONITOR_ALL", None)
                log_path = os.path.join(bot_dir, "bot.log")
                log_f = open(log_path, "ab")
                subprocess.Popen(
                    ["node", "index.js"],
                    cwd=bot_dir,
                    stdout=log_f,
                    stderr=log_f,
                    creationflags=_CREATE_NO_WINDOW,
                    shell=True,
                    env=env,
                )
                steps.append("تم تشغيل البوت من جديد")
            except Exception as e:
                messages.error(request, f"خطأ في التشغيل: {str(e)}")
                return redirect("whatsapp_integration")
            messages.success(request, " | ".join(steps) + " — امسح رمز QR الجديد الآن")
            return redirect("whatsapp_integration")
        elif action == "reprocess":
            msg_id = request.POST.get("msg_id")
            if msg_id:
                msg = get_object_or_404(WhatsAppMessage, id=msg_id)
                if (msg.message_text or "").startswith("[صورة]"):
                    # صورة — لا تُحلَّل كحوالة: فتح التعديل بدون أي بيانات مقترحة
                    return redirect("whatsapp_message_edit", msg_id=msg.id)
                amount, rate, commission, currency, phone, _ = _parse_wa_message_learned(msg.message_text)
                from urllib.parse import urlencode
                params = urlencode({
                    "phone": phone or "",
                    "amount": amount or "",
                    "rate": rate or "",
                    "commission": commission or "",
                    "currency": currency or "",
                })
                return redirect(f"{reverse('whatsapp_message_edit', args=[msg.id])}?{params}")
            all_msgs = WhatsAppMessage.objects.all()
            reprocess_ids = [int(x) for x in re.findall(r"\d+", request.POST.get("reprocess_ids") or "")]
            if reprocess_ids:
                all_msgs = all_msgs.filter(id__in=reprocess_ids)
            fixed_count = 0
            st_rate = SystemSetting.get()
            rate_timeline = _wa_rate_timeline()

            def _recompute_direction(m):
                """الاتجاه حسب المرسل: صادر = حسابنا (fromMe) أو من قائمة المخرجين · وارد = كل غير ذلك."""
                if m.edited_by in ("manual", "ai", "inline"):
                    return m.direction
                # رسائل مزامنة التاريخ القديمة: غياب المرسل الفردي (sender = المجموعة) يعني من حسابنا (fromMe)
                if m.from_me or (m.sender and m.sender == m.group_jid) or st_rate.wa_is_outbound(m.sender_pn, m.sender):
                    return "صادر"
                return "وارد"

            for msg in all_msgs:
                if msg.edited_by == "not_rate":
                    continue
                # إعادة احتساب الاتجاه لجميع الرسائل (بما فيها الصور النظيفة) حسب المرسل
                direction_changed = False
                if msg.edited_by not in ("manual", "ai", "inline"):
                    new_dir = "صادر" if (msg.from_me or st_rate.wa_is_outbound(msg.sender_pn, msg.sender)) else "وارد"
                    if new_dir != msg.direction:
                        direction_changed = True
                        try:
                            prev_dir_log = json.loads(msg.edit_log) if msg.edit_log else []
                        except Exception:
                            prev_dir_log = []
                        prev_dir_log.append({"source": "reprocess", "at": timezone.now().strftime("%Y-%m-%d %H:%M:%S"), "changes": [
                            {"field": "direction", "label": "الاتجاه", "old": msg.direction or "—", "new": new_dir},
                        ]})
                        msg.edit_log = json.dumps(prev_dir_log[-20:], ensure_ascii=False)
                        msg.direction = new_dir
                        msg.status = "معدلة"
                        msg.edited_by = "reprocess"
                        fixed_count += 1
                        msg.save()
                if (msg.message_text or "").startswith("[صورة]"):
                    # الصور تأكيد استلام فقط — أي مبلغ/رقم محفوظ عليها يُمسح (بوسترات السعر بلا مبلغ تبقى كما هي)
                    # التعديل اليدوي/الذكي الصريح من المستخدم لا يُلغى هنا
                    if msg.amount is None and not msg.phone_number:
                        continue
                    if msg.edited_by in ("manual", "ai", "inline"):
                        continue
                    old_values = {
                        "amount": ("" if msg.amount is None else str(msg.amount)),
                        "exchange_rate": ("" if msg.exchange_rate is None else str(msg.exchange_rate)),
                        "commission": ("" if msg.commission is None else str(msg.commission)),
                        "currency": msg.currency or "",
                        "phone_number": msg.phone_number or "",
                        "transfer_type": msg.transfer_type or "",
                    }
                    msg.amount = None
                    msg.exchange_rate = None
                    msg.commission = None
                    msg.currency = None
                    msg.phone_number = ""
                    new_values = {
                        "amount": "",
                        "exchange_rate": "",
                        "commission": "",
                        "currency": "",
                        "phone_number": "",
                        "transfer_type": msg.transfer_type or "",
                    }
                    field_labels = {
                        "amount": "المبلغ", "exchange_rate": "السعر", "commission": "العمولة",
                        "currency": "العملة", "phone_number": "التليفون", "transfer_type": "النوع",
                    }
                    changes = []
                    for k, nv in new_values.items():
                        if (nv or "") != (old_values.get(k) or ""):
                            changes.append({"field": k, "label": field_labels.get(k, k), "old": old_values.get(k) or "—", "new": nv or "—"})
                    if changes:
                        fixed_count += 1
                        msg.status = "معدلة"
                        msg.edited_by = "reprocess"
                        try:
                            prev_log = json.loads(msg.edit_log) if msg.edit_log else []
                        except Exception:
                            prev_log = []
                        prev_log.append({"source": "reprocess", "at": timezone.now().strftime("%Y-%m-%d %H:%M:%S"), "changes": changes})
                        msg.edit_log = json.dumps(prev_log[-20:], ensure_ascii=False)
                        msg.save()
                    continue
                amount, rate, commission, currency, _, ttype = _parse_wa_message_learned(msg.message_text)
                if not rate and amount and currency:
                    ev_rate, ev_post = _wa_rate_event_at(msg.timestamp, rate_timeline, currency)
                    if ev_rate is not None:
                        rate = _wa_pick_rate(ev_rate, ev_post, msg.message_text, ttype)
                    elif st_rate.wa_rate_currency == currency:
                        rate = st_rate.wa_current_rate
                old_values = {
                    "amount": ("" if msg.amount is None else str(msg.amount)),
                    "exchange_rate": ("" if msg.exchange_rate is None else str(msg.exchange_rate)),
                    "commission": ("" if msg.commission is None else str(msg.commission)),
                    "currency": msg.currency or "",
                    "transfer_type": msg.transfer_type or "",
                    "direction": msg.direction or "",
                }
                msg.amount = amount
                msg.exchange_rate = rate
                msg.commission = commission
                msg.currency = currency
                msg.transfer_type = ttype
                msg.direction = _recompute_direction(msg)
                new_values = {
                    "amount": ("" if msg.amount is None else str(msg.amount)),
                    "exchange_rate": ("" if msg.exchange_rate is None else str(msg.exchange_rate)),
                    "commission": ("" if msg.commission is None else str(msg.commission)),
                    "currency": msg.currency or "",
                    "transfer_type": msg.transfer_type or "",
                    "direction": msg.direction or "",
                }
                field_labels = {
                    "amount": "المبلغ", "exchange_rate": "السعر", "commission": "العمولة",
                    "currency": "العملة", "transfer_type": "النوع", "direction": "الاتجاه",
                }
                changes = []
                for k, nv in new_values.items():
                    if (nv or "") != (old_values.get(k) or ""):
                        changes.append({"field": k, "label": field_labels.get(k, k), "old": old_values.get(k) or "—", "new": nv or "—"})
                if changes:
                    fixed_count += 1
                    msg.status = "معدلة"
                    msg.edited_by = "reprocess"
                    try:
                        prev_log = json.loads(msg.edit_log) if msg.edit_log else []
                    except Exception:
                        prev_log = []
                    prev_log.append({"source": "reprocess", "at": timezone.now().strftime("%Y-%m-%d %H:%M:%S"), "changes": changes})
                    msg.edit_log = json.dumps(prev_log[-20:], ensure_ascii=False)
                msg.save()
            messages.success(request, f"تمت معالجة {all_msgs.count()} رسالة — عُدل منها {fixed_count}")
            return redirect("whatsapp_integration")
        elif action == "sync_messages":
            allow_dup = _as_bool(request.POST.get("allow_dup"), default=False)
            _write_sync_request({
                "mode": "all",
                "since": 0,
                "until": int(timezone.now().timestamp()),
                "allow_dup": allow_dup,
            })
            messages.success(
                request,
                "تم إرسال طلب سحب كل الرسائل السابقة "
                f"({'مع التكرار' if allow_dup else 'بدون تكرار'}) — تصل بتواريخها الأصلي"
            )
            return redirect(f"{reverse('whatsapp_integration')}?syncing=1")
        elif action == "sync_recent":
            last_msg = WhatsAppMessage.objects.order_by("-timestamp").first()
            if not last_msg:
                messages.error(request, "لا توجد رسائل سابقة — استخدم «سحب الكل» أولاً")
                return redirect("whatsapp_integration")
            if bot_status != "متصل":
                messages.error(request, "البوت غير مشغّل — اضغط تشغيل البوت ثم أعد المحاولة")
                return redirect("whatsapp_integration")
            # catchup: إعادة اتصال الواتساب — يرسل هو الرسائل الفائتة (offline buffer) تلقائيًا
            _write_sync_request({"mode": "catchup"})
            messages.success(
                request,
                f"تم إرسال طلب متابعة من آخر رسالة محفوظة "
                f"({last_msg.timestamp.strftime('%Y-%m-%d %H:%M')}) — "
                "ستُعاد إعادة اتصال الواتساب وتصل الرسائل الفائتة تلقائيًا"
            )
            return redirect(f"{reverse('whatsapp_integration')}?syncing=1")
        elif action == "sync_range":
            date_from = (request.POST.get("date_from") or "").strip()
            date_to = (request.POST.get("date_to") or "").strip()
            allow_dup = _as_bool(request.POST.get("allow_dup"), default=False)
            if not date_from or not date_to:
                messages.error(request, "يجب تحديد تاريخ البداية والنهاية")
                return redirect("whatsapp_integration")
            try:
                d1 = datetime.strptime(date_from, "%Y-%m-%d")
                d2 = datetime.strptime(date_to, "%Y-%m-%d")
            except ValueError:
                messages.error(request, "صيغة التاريخ غير صحيحة")
                return redirect("whatsapp_integration")
            if d2 < d1:
                messages.error(request, "تاريخ النهاية يجب أن يكون بعد تاريخ البداية")
                return redirect("whatsapp_integration")
            since_ts = int(d1.replace(tzinfo=WA_TZ).timestamp())
            until_ts = int(d2.replace(hour=23, minute=59, second=59, tzinfo=WA_TZ).timestamp())
            if until_ts > int(timezone.now().timestamp()) + 60:
                until_ts = int(timezone.now().timestamp())
            _write_sync_request({
                "mode": "range",
                "since": since_ts,
                "until": until_ts,
                "allow_dup": allow_dup,
            })
            messages.success(
                request,
                f"تم إرسال طلب سحب رسائل من {date_from} إلى {date_to} "
                f"({'مع التكرار' if allow_dup else 'بدون تكرار'})"
            )
            return redirect(f"{reverse('whatsapp_integration')}?syncing=1")
        elif action == "save_monitor_all":
            setting = SystemSetting.get()
            setting.monitor_all_groups = _as_bool(request.POST.get("monitor_all_groups"), default=False)
            setting.save()
            if setting.monitor_all_groups:
                messages.success(request, "تم تفعيل استقبال رسائل كل المجموعات")
            else:
                messages.success(request, "تم إلغاء استقبال كل المجموعات - سيتم الاعتماد على المجموعة المحفوظة")
            return redirect("whatsapp_integration")
        elif action == "save_group":
            group_jid = request.POST.get("group_jid", "").strip()
            setting = SystemSetting.get()
            group_jid = _normalize_group_jid(group_jid)
            setting.monitored_group_jid = group_jid
            setting.monitor_all_groups = False
            setting.save()
            messages.success(request, "تم حفظ معرف المجموعة")
            return redirect("whatsapp_integration")
        elif action == "save_groups_multi":
            raw = request.POST.get("group_jids", "")
            jids = []
            for part in raw.split(","):
                j = _normalize_group_jid(part.strip())
                if j and j not in jids:
                    jids.append(j)
            setting = SystemSetting.get()
            setting.monitored_group_jids = ",".join(jids)
            if jids:
                setting.monitored_group_jid = jids[0]
                setting.monitor_all_groups = False
            setting.save()
            messages.success(request, f"تم حفظ {len(jids)} غرفة للمراقبة")
            return redirect("whatsapp_integration")
        elif action == "save_full_history":
            setting = SystemSetting.get()
            setting.sync_full_history = _as_bool(request.POST.get("sync_full_history"), default=False)
            setting.save()
            if setting.sync_full_history:
                messages.success(request, "تم تفعيل مزامنة التاريخ الكامل - أوقف البوت ثم أعد تشغيله (ويفضل حذف الجلسة وإعادة الربط)")
            else:
                messages.success(request, "تم إلغاء مزامنة التاريخ الكامل")
            return redirect("whatsapp_integration")
        elif action == "save_outbound_senders":
            setting = SystemSetting.get()
            raw = (request.POST.get("wa_outbound_senders") or "").strip()
            # تنظيف: احتفظ بالأرقام والفاصلة/الفاصلة العربية فقط
            cleaned = re.sub(r"[^\d,،\s]", "", raw)
            parts = [p.strip() for p in re.split(r"[,،]", cleaned) if re.sub(r"\D", "", p)]
            setting.wa_outbound_senders = ",".join(parts)
            setting.save(update_fields=["wa_outbound_senders"])
            messages.success(request, f"تم حفظ {len(parts)} رقم كمخرج (صادر) — اضغط «المصحح» لإعادة احتساب اتجاه الرسائل القديمة")
            return redirect("whatsapp_integration")
        elif action == "delete_session":
            import shutil
            session_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "whatsapp-bot", "auth_session")
            if os.path.exists(session_path):
                shutil.rmtree(session_path)
                messages.success(request, "تم حذف الجلسة")
            else:
                messages.error(request, "لا توجد جلسة")
            try:
                qr_state = WhatsAppQRState.get()
                qr_state.qr_code = None
                qr_state.status = "waiting"
                qr_state.save()
            except Exception:
                pass
            return redirect("whatsapp_integration")
        elif action == "delete_all_messages":
            count = WhatsAppMessage.objects.count()
            WhatsAppMessage.objects.all().delete()
            messages.success(request, f"تم حذف جميع الرسائل ({count})")
            return redirect("whatsapp_integration")
        elif action == "delete_empty_messages":
            from django.db.models import Q as _Q
            ids_raw = (request.POST.get("delete_ids") or "").strip()
            ids = []
            if ids_raw:
                for part in ids_raw.split(","):
                    part = part.strip()
                    if part.isdigit():
                        ids.append(int(part))
            if ids:
                empty_qs = WhatsAppMessage.objects.filter(id__in=ids)
            else:
                # الصور غير إعلانات السعر (بلا مبلغ/رقم/سعر) تدخل في الحذف — إعلانات السعر محمية بشرط السعر
                empty_qs = WhatsAppMessage.objects.filter(
                    _Q(amount__isnull=True) | _Q(amount=0),
                    exchange_rate__isnull=True,
                ).filter(_Q(phone_number__isnull=True) | _Q(phone_number=""))
            deleted_count = empty_qs.count()
            empty_qs.delete()
            messages.success(request, f"تم حذف {deleted_count} رسالة غير مفيدة (بلا حوالة/رقم/سعر)")
            return redirect("whatsapp_integration")
        elif action == "recompute_rates":
            st_rate = SystemSetting.get()
            # 1) إعادة مسح الرسائل النصية للكشف عن بوسترات سعر جديدة
            for msg in WhatsAppMessage.objects.all().order_by("timestamp", "id"):
                if msg.amount is not None:
                    continue
                if msg.exchange_rate is not None and msg.exchange_rate >= 1:
                    continue
                text = msg.message_text or ""
                if not text or text.startswith("[صورة]"):
                    continue
                amount, rate, commission, currency, phone, ttype = _parse_wa_message_learned(text)
                if rate and rate >= 1 and not amount and not phone:
                    poster_post_rate = _wa_extract_post_rate(text, rate)
                    msg.exchange_rate = rate
                    msg.post_rate = poster_post_rate
                    msg.currency = currency or "ج م"
                    msg.transfer_type = ttype
                    msg.edited_by = "reprocess"
                    msg.save(update_fields=["exchange_rate", "post_rate", "currency", "transfer_type", "edited_by"])
            
            # 2) للرسائل الصورية التي لها تحليل محفوظ: استخدم سعر الصورة كمرجع
            for msg in WhatsAppMessage.objects.filter(image_rate__isnull=False).exclude(image_rate__lt=1).order_by("timestamp", "id"):
                if msg.amount is not None:
                    # حوالة بصورة - حدث سعر الصرف من تحليل الصورة
                    if msg.image_rate and msg.image_rate >= 1:
                        msg.exchange_rate = msg.image_rate
                        if msg.image_currency in ("ج م", "د ل"):
                            msg.currency = msg.image_currency
                        if msg.image_post_rate:
                            msg.post_rate = msg.image_post_rate
                        if msg.image_transfer_type:
                            msg.transfer_type = msg.image_transfer_type
                        msg.edited_by = "reprocess_image"
                        msg.save(update_fields=["exchange_rate", "post_rate", "currency", "transfer_type", "edited_by"])
                elif msg.exchange_rate and msg.exchange_rate >= 1:
                    # بوستر سعر بصورة - تأكد من حفظ post_rate
                    if msg.image_post_rate and not msg.post_rate:
                        msg.post_rate = msg.image_post_rate
                        msg.save(update_fields=["post_rate"])
            
            rate_timeline = _wa_rate_timeline()
            checked = 0
            updated = 0
            for msg in WhatsAppMessage.objects.all().order_by("timestamp", "id"):
                if msg.amount is None:
                    continue
                if msg.edited_by and msg.edited_by not in ("reprocess", "timeline", "reprocess_image"):
                    continue
                checked += 1
                old_currency = (msg.currency or "").strip()
                _, parsed_rate, parsed_commission, parsed_currency, _, _ = _parse_wa_message_learned(msg.message_text)
                cur = old_currency
                cur_changed = False
                if not cur and parsed_currency:
                    msg.currency = parsed_currency
                    cur = parsed_currency
                    cur_changed = True
                if cur == "د ل":
                    new_rate = None
                elif rate_timeline:
                    # آخر إعلان سعر قبل الحوالة هو المرجع حتى لو ذكر نصها سعرًا مخالفًا (سعر البريد للبريد فقط)
                    ev_rate, ev_post = _wa_rate_event_at(msg.timestamp, rate_timeline, cur)
                    if ev_rate is not None:
                        new_rate = _wa_pick_rate(ev_rate, ev_post, msg.message_text, msg.transfer_type)
                    else:
                        # للرسائل الصورية: استخدم سعر الصورة المحفوظ كاحتياطي
                        if msg.image_rate and msg.image_rate >= 1:
                            new_rate = msg.image_rate
                        else:
                            new_rate = parsed_rate
                else:
                    # لا يوجد تايم لاين - للرسائل الصورية استخدم سعر الصورة
                    if msg.image_rate and msg.image_rate >= 1:
                        new_rate = msg.image_rate
                    else:
                        new_rate = parsed_rate
                old_rate = msg.exchange_rate
                if (new_rate or 0) == (old_rate or 0) and not cur_changed:
                    continue
                updated += 1
                msg.exchange_rate = new_rate
                msg.edited_by = "timeline"
                try:
                    prev_log = json.loads(msg.edit_log) if msg.edit_log else []
                except Exception:
                    prev_log = []
                changes = []
                if cur_changed:
                    changes.append({"field": "currency", "label": "العملة", "old": old_currency or "—", "new": cur})
                if (new_rate or 0) != (old_rate or 0):
                    changes.append({
                        "field": "exchange_rate", "label": "السعر",
                        "old": ("—" if old_rate is None else str(old_rate)),
                        "new": ("—" if new_rate is None else str(new_rate)),
                    })
                prev_log.append({
                    "source": "rate_timeline",
                    "at": timezone.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "changes": changes,
                })
                msg.edit_log = json.dumps(prev_log[-20:], ensure_ascii=False)
                fields = ["exchange_rate", "edited_by", "edit_log"]
                if cur_changed:
                    fields.append("currency")
                msg.save(update_fields=fields)
            if rate_timeline:
                last_ts, last_rate, last_post, last_cur = rate_timeline[-1]
                st_rate.wa_current_rate = last_rate
                st_rate.wa_post_rate = last_post
                st_rate.wa_rate_currency = last_cur
                st_rate.wa_rate_updated = last_ts
                st_rate.save(update_fields=["wa_current_rate", "wa_post_rate", "wa_rate_currency", "wa_rate_updated"])
            messages.success(request, f"تمت إعادة احتساب الأسعار: فُحصت {checked} حوالة، عُدّل منها {updated} — أحداث السعر {len(rate_timeline)}")
            return redirect("whatsapp_integration")
        elif action == "exclude_rate_poster":
            msg = get_object_or_404(WhatsAppMessage, id=request.POST.get("msg_id"))
            old_rate = msg.exchange_rate
            msg.exchange_rate = None
            msg.edited_by = "not_rate"
            msg.status = "ملغية"
            try:
                prev_log = json.loads(msg.edit_log) if msg.edit_log else []
            except Exception:
                prev_log = []
            prev_log.append({
                "source": "exclude_rate_poster",
                "at": timezone.now().strftime("%Y-%m-%d %H:%M:%S"),
                "changes": [{
                    "field": "exchange_rate", "label": "السعر",
                    "old": ("—" if old_rate is None else str(old_rate)), "new": "مستبعد من إعلانات السعر",
                }],
            })
            msg.edit_log = json.dumps(prev_log[-20:], ensure_ascii=False)
            msg.save(update_fields=["exchange_rate", "edited_by", "status", "edit_log"])
            messages.success(request, f"تم استبعاد الرسالة من إعلانات السعر (كان {old_rate or '—'}) — الحوالات بعدها تُحتسب على السعر السابق")
            return redirect("whatsapp_integration")
        elif action == "delete_inside_range":
            date_from = (request.POST.get("date_from") or "").strip()
            date_to = (request.POST.get("date_to") or "").strip()
            if not date_from or not date_to:
                messages.error(request, "يجب تحديد تاريخ البداية والنهاية أولاً (من فلاتر الشريط)")
                return redirect("whatsapp_integration")
            try:
                datetime.strptime(date_from, "%Y-%m-%d")
                datetime.strptime(date_to, "%Y-%m-%d")
            except ValueError:
                messages.error(request, "صيغة التاريخ غير صحيحة")
                return redirect("whatsapp_integration")
            if date_to < date_from:
                messages.error(request, "تاريخ النهاية يجب أن يكون بعد تاريخ البداية")
                return redirect("whatsapp_integration")
            qs_in = WhatsAppMessage.objects.filter(timestamp__date__gte=date_from, timestamp__date__lte=date_to)
            deleted_count = qs_in.count()
            qs_in.delete()
            messages.success(
                request,
                f"تم حذف {deleted_count} رسالة بين {date_from} و {date_to} — "
                "بقيت الرسائل خارج هذا المدى"
            )
            return redirect("whatsapp_integration")
    setting = SystemSetting.get()
    # عند التحويل بـ ?syncing=1 يعمل جافاسكريبت في المتصفح بجمع النتيجة — لا نستهلكها هنا
    if not request.GET.get("syncing"):
        result = _consume_sync_result()
        if result:
            level, text = _sync_result_message(result)
            if level == "success":
                messages.success(request, text)
            else:
                messages.error(request, text)
    return render(request, "whatsapp_integration.html", {
        "title": "ربط الواتساب",
        "messages_list": messages_list,
        "bot_status": bot_status,
        "monitored_group": setting.monitored_group_jid,
        "monitored_group_jids": setting.monitored_group_jids,
        "monitor_all_groups": setting.monitor_all_groups,
        "sync_full_history": setting.sync_full_history,
        "wa_current_rate": setting.wa_current_rate,
        "wa_rate_currency": setting.wa_rate_currency,
        "wa_rate_updated": setting.wa_rate_updated,
        "wa_outbound_senders": setting.wa_outbound_senders,
        "gemini_api_key": setting.gemini_api_key or "",
        "group_names": _wa_group_names(),
    })


@login_required_custom
def whatsapp_sync_status(request):
    """تستهلك نتيجة السحب من البوت وتعيدها JSON — يستخدمها جافاسكريبت بعد أزرار المزامنة."""
    result = _consume_sync_result()
    if not result:
        return JsonResponse({"done": False})
    level, text = _sync_result_message(result)
    return JsonResponse({"done": True, "ok": level == "success", "text": text})


@csrf_exempt
def whatsapp_config(request):
    setting = SystemSetting.get()
    return JsonResponse({
        "group_jid": setting.monitored_group_jid or "",
        "group_jids": setting.monitored_group_jids or "",
        "monitor_all": bool(setting.monitor_all_groups),
        "sync_full_history": bool(setting.sync_full_history),
        "gemini_api_key": setting.gemini_api_key or "",
    })


@csrf_exempt
def whatsapp_report_group(request):
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            group_jid = _normalize_group_jid(data.get("group_jid", ""))
            if group_jid:
                setting = SystemSetting.get()
                setting.monitored_group_jid = group_jid
                setting.save()
                return JsonResponse({"ok": True, "group_jid": group_jid})
            return JsonResponse({"ok": False, "error": "no group_jid"})
        except Exception as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
    return JsonResponse({"ok": False, "error": "method not allowed"}, status=405)


@csrf_exempt
def whatsapp_ai_analyze(request):
    import re
    if request.method != "POST":
        return JsonResponse({"ok": False}, status=405)
    try:
        data = json.loads(request.body)
        ids = data.get("ids") or []
        results = []
        for msg in WhatsAppMessage.objects.filter(id__in=ids):
            text = msg.message_text or ""
            if text.startswith("[صورة]"):
                # الصور تأكيد استلام فقط — لا تُعرض كحوالات في التحليل الذكي أبداً
                results.append({
                    "id": msg.id,
                    "text": text[:300],
                    "amount": None,
                    "rate": (msg.exchange_rate if msg.amount is None else None),
                    "currency": (msg.currency if msg.amount is None else None),
                    "phone": "",
                    "phone_fixed": False,
                    "phone_valid": False,
                    "ttype": msg.transfer_type,
                    "direction": msg.direction,
                    "is_transfer": False,
                    "is_image": True,
                    "missing_fields": [],
                })
                continue
            amount, rate, commission, currency, phone, ttype = _parse_wa_message_learned(text)
            phone_fixed = False
            phone_valid = False
            if phone:
                digits = re.sub(r'\D', '', phone)
                if len(digits) == 9 and digits.startswith('9'):
                    phone = '0' + digits
                    phone_fixed = True
                    phone_valid = True
                elif len(digits) == 10 and digits.startswith('1'):
                    phone = '0' + digits
                    phone_fixed = True
                    phone_valid = True
                elif len(digits) == 10 and digits.startswith('09'):
                    phone_valid = True
                elif len(digits) == 11 and digits.startswith('01'):
                    phone_valid = True
                else:
                    phone_valid = False
            missing = []
            if not amount:
                missing.append('amount')
            if not phone:
                missing.append('phone')
            elif not phone_valid:
                missing.append('phone')
            if not rate:
                missing.append('rate')
            if not currency:
                missing.append('currency')
            is_transfer = bool(amount and phone and phone_valid)
            results.append({
                "id": msg.id,
                "text": text[:300],
                "amount": amount,
                "rate": rate,
                "currency": currency,
                "phone": phone,
                "phone_fixed": phone_fixed,
                "phone_valid": phone_valid,
                "ttype": ttype,
                "direction": msg.direction,
                "is_transfer": is_transfer,
                "missing_fields": missing,
            })
        return JsonResponse({"ok": True, "results": results})
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=400)


_GROUPS_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "whatsapp-bot", "groups.json")
_PARTICIPANTS_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "whatsapp-bot", "participants.json")


def _participant_match_qs(phone="", lid="", jid=""):
    """رسائل مرسل معيّن: مطابقة رقم الهاتف في sender_pn أو معرف LID/الهاتف في sender."""
    phone = re.sub(r"\D", "", phone or "").lstrip("0")
    cond = models.Q(pk__in=[])
    if phone:
        cond |= models.Q(sender_pn=phone) | models.Q(sender_pn__endswith=phone)
        cond |= models.Q(sender=phone + "@s.whatsapp.net") | models.Q(sender=phone)
    for v in (lid, jid):
        v = (v or "").strip()
        if not v:
            continue
        cond |= models.Q(sender=v)
        base = v.split("@")[0]
        if base:
            cond |= models.Q(sender=base)
    return WhatsAppMessage.objects.filter(cond)


def _wa_group_names():
    names = {}
    try:
        if os.path.exists(_GROUPS_FILE):
            with open(_GROUPS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            for g in data.get("groups") or []:
                gid = str(g.get("id") or "").strip()
                gname = str(g.get("name") or "").strip()
                if gid and gname:
                    names[gid] = gname
    except Exception:
        pass
    return names


@csrf_exempt
def whatsapp_groups(request):
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            groups = data.get("groups") or []
            clean = []
            for g in groups:
                gid = _normalize_group_jid(str(g.get("id", "")))
                if gid:
                    clean.append({
                        "id": gid,
                        "name": str(g.get("name", ""))[:120],
                        "members": int(g.get("members") or 0),
                    })
            with open(_GROUPS_FILE, "w", encoding="utf-8") as f:
                json.dump({"groups": clean, "updated_at": int(timezone.now().timestamp())}, f, ensure_ascii=False)
            return JsonResponse({"ok": True, "count": len(clean)})
        except Exception as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
    groups = []
    updated_at = 0
    if os.path.exists(_GROUPS_FILE):
        try:
            with open(_GROUPS_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            groups = d.get("groups") or []
            updated_at = int(d.get("updated_at") or 0)
        except Exception:
            pass
    return JsonResponse({"ok": True, "groups": groups, "updated_at": updated_at})


@csrf_exempt
def whatsapp_participants(request):
    """قائمة مشتركي الغرف: استقبال من البوت (POST) أو عرض مع الحالة (GET)."""
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            groups_in = data.get("groups") or []
            st = SystemSetting.get()
            lid_map = st.wa_lid_map_dict()
            lid_changed = False
            clean = []
            for g in groups_in:
                gid = _normalize_group_jid(str(g.get("group_jid") or g.get("id") or ""))
                if not gid:
                    continue
                parts = []
                for p in (g.get("participants") or []):
                    phone = re.sub(r"\D", "", str(p.get("phone") or ""))
                    lid = str(p.get("lid") or "").strip()
                    pjid = str(p.get("jid") or "").strip()
                    if not phone and "@s.whatsapp.net" in pjid:
                        phone = re.sub(r"\D", "", pjid.split("@")[0])
                    if lid and phone and lid_map.get(lid) != phone:
                        lid_map[lid] = phone
                        lid_changed = True
                    parts.append({
                        "phone": phone,
                        "lid": lid,
                        "jid": pjid,
                        "name": str(p.get("name") or "")[:120],
                        "admin": str(p.get("admin") or ""),
                    })
                clean.append({
                    "group_jid": gid,
                    "group_name": str(g.get("group_name") or "")[:120],
                    "participants": parts,
                })
            if lid_changed:
                st.wa_lid_map = json.dumps(lid_map, ensure_ascii=False)
                st.save(update_fields=["wa_lid_map"])
            with open(_PARTICIPANTS_FILE, "w", encoding="utf-8") as f:
                json.dump({"groups": clean, "updated_at": int(timezone.now().timestamp())}, f, ensure_ascii=False)
            return JsonResponse({"ok": True, "groups": len(clean)})
        except Exception as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
    groups = []
    updated_at = 0
    if os.path.exists(_PARTICIPANTS_FILE):
        try:
            with open(_PARTICIPANTS_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            groups = d.get("groups") or []
            updated_at = int(d.get("updated_at") or 0)
        except Exception:
            pass
    st = SystemSetting.get()
    for g in groups:
        rows = []
        for p in (g.get("participants") or []):
            phone = p.get("phone") or ""
            lid = p.get("lid") or ""
            rows.append({
                "name": p.get("name") or "",
                "phone": phone,
                "lid": lid,
                "jid": p.get("jid") or "",
                "admin": p.get("admin") or "",
                "outbound": st.wa_is_outbound(phone, lid),
                "messages": _participant_match_qs(phone, lid, p.get("jid") or "").count(),
            })
        rows.sort(key=lambda r: (not r["outbound"], r["name"] or r["phone"]))
        g["rows"] = rows
    return JsonResponse({"ok": True, "groups": groups, "updated_at": updated_at})


def whatsapp_participants_refresh(request):
    """طلب جلب مشتركي الغرف من واتساب عبر البوت (تحديث فوري بدون إعادة ربط)."""
    if request.method == "POST":
        _write_sync_request({"mode": "participants"})
        return JsonResponse({"ok": True})
    return JsonResponse({"ok": False, "error": "method not allowed"}, status=405)


@csrf_exempt
def whatsapp_participant_toggle(request):
    """تبديل تصنيف مشترك صادر/وارد فورًا — يُحدّث القائمة ويعيد تصنيف رسائله دون إعادة تشغيل البوت."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "method not allowed"}, status=405)
    try:
        data = json.loads(request.body or "{}")
        phone = re.sub(r"\D", "", str(data.get("phone") or "")).lstrip("0")
        lid = str(data.get("lid") or "").strip()
        jid = str(data.get("jid") or "").strip()
        outbound = _as_bool(data.get("outbound"), default=False)
        if not phone and not lid:
            return JsonResponse({"ok": False, "error": "رقم غير صالح"}, status=400)
        st = SystemSetting.get()
        nums = st.wa_outbound_list()
        if phone:
            if outbound:
                if not any(phone.endswith(n) or n.endswith(phone) for n in nums):
                    nums.append(phone)
            else:
                nums = [n for n in nums if not (phone.endswith(n) or n.endswith(phone))]
        st.wa_outbound_senders = ",".join(nums)
        fields = ["wa_outbound_senders"]
        if lid and phone:
            lid_map = st.wa_lid_map_dict()
            if lid_map.get(lid) != phone:
                lid_map[lid] = phone
                st.wa_lid_map = json.dumps(lid_map, ensure_ascii=False)
                fields.append("wa_lid_map")
        st.save(update_fields=fields)
        matched = 0
        reclassified = 0
        for m in _participant_match_qs(phone, lid, jid):
            matched += 1
            if m.edited_by in ("manual", "ai", "inline"):
                continue
            new_dir = "صادر" if (m.from_me or (m.sender and m.sender == m.group_jid) or st.wa_is_outbound(m.sender_pn, m.sender)) else "وارد"
            if new_dir == m.direction:
                continue
            try:
                log = json.loads(m.edit_log) if m.edit_log else []
            except Exception:
                log = []
            log.append({"source": "participant", "at": timezone.now().strftime("%Y-%m-%d %H:%M:%S"), "changes": [
                {"field": "direction", "label": "الاتجاه", "old": m.direction or "—", "new": new_dir},
            ]})
            m.edit_log = json.dumps(log[-20:], ensure_ascii=False)
            m.direction = new_dir
            m.status = "معدلة"
            if m.edited_by != "reprocess":
                m.edited_by = "participant"
            m.save(update_fields=["direction", "status", "edited_by", "edit_log"])
            reclassified += 1
        return JsonResponse({"ok": True, "outbound": outbound, "matched": matched, "reclassified": reclassified})
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=400)


@csrf_exempt
def whatsapp_anchor(request):
    since = 0
    try:
        since = int(request.GET.get("since") or 0)
    except (TypeError, ValueError):
        since = 0
    qs = WhatsAppMessage.objects.exclude(wamsg_id="").order_by("timestamp")
    setting = SystemSetting.get()
    jids = [j for j in (setting.monitored_group_jids or "").split(",") if j.strip()]
    if not jids and setting.monitored_group_jid:
        jids = [setting.monitored_group_jid]
    if jids:
        qs = qs.filter(group_jid__in=jids)
    anchor = None
    covers_since = False
    if since:
        since_dt = datetime.fromtimestamp(since, WA_TZ).replace(tzinfo=None)
        anchor = qs.filter(timestamp__gte=since_dt).first()
        covers_since = anchor is not None
    if anchor is None:
        anchor = qs.last()
        covers_since = anchor is not None and _naive_to_unix(anchor.timestamp) >= since
    if anchor is None:
        return JsonResponse({"available": False, "has_wamsg": False})
    return JsonResponse({
        "available": True,
        "has_wamsg": True,
        "covers_since": covers_since,
        "id": anchor.wamsg_id,
        "from_me": bool(anchor.from_me),
        "ts": _naive_to_unix(anchor.timestamp),
    })


@csrf_exempt
def whatsapp_bulk_delete(request):
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            ids = data.get("ids", [])
            if ids:
                deleted = WhatsAppMessage.objects.filter(id__in=ids).delete()
                return JsonResponse({"ok": True, "count": deleted[0]})
            return JsonResponse({"ok": False, "error": "no ids"})
        except Exception as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
    return JsonResponse({"ok": False, "error": "method not allowed"}, status=405)


@csrf_exempt
def whatsapp_qr_update(request):
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            state = WhatsAppQRState.get()
            state.qr_code = data.get("qr")
            state.status = data.get("status", "disconnected")
            state.save()
            return JsonResponse({"ok": True})
        except Exception:
            return JsonResponse({"ok": False}, status=400)
    return JsonResponse({"ok": False}, status=405)


def whatsapp_qr_status(request):
    import qrcode
    import base64
    from io import BytesIO
    state = WhatsAppQRState.get()
    qr_data = state.qr_code
    if qr_data and state.status == "waiting":
        qr = qrcode.QRCode(version=1, box_size=10, border=4)
        qr.add_data(qr_data)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buffer = BytesIO()
        img.save(buffer, format="PNG")
        img_str = base64.b64encode(buffer.getvalue()).decode()
        return JsonResponse({"qr": img_str, "status": state.status})
    return JsonResponse({"qr": qr_data, "status": state.status})


@csrf_exempt
def whatsapp_webhook(request):
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            text = data.get("message", "")
            sender = data.get("sender", "")
            jid = data.get("jid", "")
            wamsg_id = str(data.get("msg_id") or "").strip()
            allow_dup = _as_bool(data.get("allow_dup"), default=True)
            if not allow_dup and _wa_is_duplicate(wamsg_id, sender, jid, text):
                return JsonResponse({"status": "success", "saved": False, "duplicate": True})
            amount, rate, commission, currency, phone, ttype = _parse_wa_message_learned(text)
            from_image = _as_bool(data.get("from_image"), default=False)
            img_rate = img_currency = img_amount = img_phone = img_ttype = img_post_rate = img_summary = None
            if from_image:
                img_rate = data.get("image_rate")
                img_post_rate = data.get("image_post_rate")
                img_currency = data.get("image_currency")
                img_amount = data.get("image_amount")
                img_phone = data.get("image_phone")
                img_ttype = data.get("image_ttype")
                img_summary = data.get("image_summary") or ""
                if img_currency and not currency:
                    cur = str(img_currency).strip()
                    if cur in ("ج م", "د ل"):
                        currency = cur
            st = SystemSetting.get()
            msg_ts = _wa_ts_to_naive(data.get("timestamp"))
            # الاتجاه حسب المرسل لا العملة: صادر = حسابنا (fromMe) أو من قائمة المخرجين · وارد = كل غير ذلك
            sender_pn = re.sub(r"\D", "", str(data.get("sender_pn") or ""))
            from_me = _as_bool(data.get("from_me"), default=False)
            # معلومات إعادة التوجيه
            is_forwarded = _as_bool(data.get("is_forwarded"), default=False)
            forwarding_score = int(data.get("forwarding_score") or 0)
            original_sender = data.get("original_sender", "") or ""
            # إذا كانت معاد توجيهها، استخدم المرسل الأصلي لتحديد الاتجاه
            effective_sender = original_sender if is_forwarded and original_sender else sender
            effective_sender_pn = re.sub(r"\D", "", str(original_sender.split("@")[0])) if is_forwarded and original_sender else sender_pn
            if sender_pn and sender.endswith("@lid"):
                try:
                    lid_map = st.wa_lid_map_dict()
                    if lid_map.get(sender) != sender_pn:
                        lid_map[sender] = sender_pn
                        st.wa_lid_map = json.dumps(lid_map, ensure_ascii=False)
                        st.save(update_fields=["wa_lid_map"])
                except Exception:
                    pass
            direction = "صادر" if (from_me or st.wa_is_outbound(effective_sender_pn, effective_sender)) else "وارد"
            # الصور: إذا كانت بوستر سعر (سعر فقط بلا مبلغ/هاتف) → حدث السعر
            # إذا كانت حوالة بصورة (مع مبلغ/هاتف) → استخدم سعر الصورة كـ exchange_rate
            is_image_msg = from_image or str(text or "").startswith("[صورة]")
            poster_post_rate = None
            poster_rate = None
            is_rate_poster = False
            if is_image_msg:
                if from_image and (img_rate or img_amount or img_phone):
                    # المرجع بيانات الذكاء الاصطناعي المنظمة لا نص الوصف
                    is_rate_poster = bool(img_rate and not img_amount and not img_phone)
                    poster_rate = img_rate
                    if is_rate_poster and img_post_rate is not None:
                        try:
                            poster_post_rate = float(img_post_rate)
                        except (TypeError, ValueError):
                            poster_post_rate = None
                    if is_rate_poster and poster_post_rate is None:
                        poster_post_rate = _wa_extract_post_rate(text, poster_rate)
                else:
                    is_rate_poster = bool(rate and not amount and not phone)
                    poster_rate = rate
                    if is_rate_poster:
                        poster_post_rate = _wa_extract_post_rate(text, rate)
                if is_rate_poster:
                    poster_rate_val = float(poster_rate)
                    poster_currency = (str(img_currency).strip() if img_currency in ("ج م", "د ل") else (currency or "ج م"))
                    try:
                        st.wa_current_rate = poster_rate_val
                        st.wa_post_rate = float(poster_post_rate) if poster_post_rate is not None else None
                        st.wa_rate_currency = poster_currency
                        st.wa_rate_updated = timezone.now()
                        st.save(update_fields=["wa_current_rate", "wa_post_rate", "wa_rate_currency", "wa_rate_updated"])
                    except (ValueError, TypeError):
                        pass
                    rate = poster_rate_val
                    currency = poster_currency
                else:
                    # حوالة بصورة: استخدم سعر الصورة كسعر صرف إذا وجد
                    if from_image and img_rate and img_rate >= 1:
                        rate = float(img_rate)
                        if img_currency and img_currency in ("ج م", "د ل"):
                            currency = img_currency
                        if img_post_rate:
                            poster_post_rate = float(img_post_rate)
                        if img_ttype:
                            ttype = str(img_ttype)
                    # إذا لا يوجد سعر في الصورة، خذ من التايم لاين/الإعدادات
                    elif not rate and currency and currency != "د ل":
                        ev_rate, ev_post = _wa_rate_event_at(msg_ts, currency=currency)
                        if ev_rate is not None:
                            rate = _wa_pick_rate(ev_rate, ev_post, text, ttype)
                        elif st.wa_rate_currency == currency:
                            rate = st.wa_current_rate
                            if _wa_is_post(text, ttype) and st.wa_post_rate is not None:
                                rate = st.wa_post_rate
                    rate = None if rate is None else rate
                    poster_post_rate = None
                amount = None
                phone = ''
                commission = None
                # ttype already set from image analysis if available
            elif rate and not amount and not phone and (not currency or currency == "ج م"):
                # إعلان سعر نصي (ليس صورة)
                poster_rate = rate
                poster_post_rate = _wa_extract_post_rate(text, rate)
                try:
                    st.wa_current_rate = float(poster_rate)
                    st.wa_post_rate = float(poster_post_rate) if poster_post_rate is not None else None
                    st.wa_rate_currency = currency or "ج م"
                    st.wa_rate_updated = msg_ts
                    st.save(update_fields=["wa_current_rate", "wa_post_rate", "wa_rate_currency", "wa_rate_updated"])
                except (ValueError, TypeError):
                    pass
            elif amount and currency:
                # جدول إعلانات السعر هو المرجع: أي حوالة تأخذ آخر سعر معلن قبلها حتى لو ذكر نصها سعرًا مخالفًا
                # وسعر البريد الأدنى يُطبّق فقط إذا ذُكر البريد في الحوالة أو في نوعها
                if currency == "د ل":
                    rate = None
                else:
                    ev_rate, ev_post = _wa_rate_event_at(msg_ts, currency=currency)
                    if ev_rate is not None:
                        rate = _wa_pick_rate(ev_rate, ev_post, text, ttype)
                    elif rate is None and st.wa_rate_currency == currency:
                        rate = st.wa_current_rate
                        # استخدام سعر البريد من الإعدادات كاحتياطي
                        if _wa_is_post(text, ttype) and st.wa_post_rate is not None:
                            rate = st.wa_post_rate
            msg = WhatsAppMessage.objects.create(
                sender=sender,
                group_jid=jid,
                phone_number=phone,
                message_text=text,
                amount=amount,
                exchange_rate=rate,
                post_rate=poster_post_rate,
                commission=commission,
                currency=currency,
                direction=direction,
                status=data.get("status", "فعالة"),
                transfer_type=ttype,
                wamsg_id=wamsg_id,
                timestamp=msg_ts,
                from_me=from_me,
                sender_pn=sender_pn,
                is_forwarded=is_forwarded,
                forwarding_score=forwarding_score,
                original_sender=original_sender,
                # تحليل الصورة
                image_rate=float(img_rate) if from_image and img_rate else None,
                image_post_rate=float(img_post_rate) if from_image and img_post_rate else None,
                image_currency=str(img_currency) if from_image and img_currency else "",
                image_amount=float(img_amount) if from_image and img_amount else None,
                image_phone=str(img_phone) if from_image and img_phone else "",
                image_transfer_type=str(img_ttype) if from_image and img_ttype else "",
                image_summary=str(img_summary) if from_image and img_summary else "",
            )
            return JsonResponse({"status": "success", "saved": True})
        except Exception as e:
            import traceback
            traceback.print_exc()
            return JsonResponse({"status": "error", "detail": str(e)}, status=400)
    return JsonResponse({"status": "error"}, status=405)


_WA_SUMMARY_RE = re.compile(
    r'المطلوب|الإجمالي|الاجمالي|اجمالي|المجموع|كشف\s*حساب|كشف\s*الحساب|الرصيد\s*الكلي|الرصيد\s*الحالي|صافي\s*الرصيد|المنقول|المحول|المرحول|المتبقي|الباقي\s*عليه',
    re.IGNORECASE,
)
_WA_TRANSFER_ACTION_RE = re.compile(
    r'فودافون|فودافـون|انستا|استلا|حوالة|حواله|تسليم|استلام|شحن|كاش|محفظة|زاجل|الزاجل|وصلت|سلمت|أرسلت|ارسلت|استلمت|تحويل',
    re.IGNORECASE,
)


def _wa_is_summary_line(text):
    """سطور كشف حساب/أرصدة معلنة (مثل: المطلوب من الشركة مبلغ...) — ليست حوالة ولا تُدخل في الكشف."""
    if not text:
        return False
    if not _WA_SUMMARY_RE.search(text):
        return False
    t = re.sub(r'@\d{6,}', ' ', text)
    if re.search(r'(?<!\d)(01\d{9}|09\d{9}|0\d{9})(?!\d)', t):
        return False
    return not _WA_TRANSFER_ACTION_RE.search(text)


def _wa_is_question_line(text):
    """رسائل أسئلة مثل «اخر حوالة ... 10000 مصري على كم؟» — سؤال عن السعر لا حوالة حقيقية."""
    if not text:
        return False
    t = re.sub(r'@\d{6,}', ' ', text)
    if re.search(r'(?<!\d)(01\d{9}|09\d{9}|0\d{9})(?!\d)', t):
        return False
    return bool(re.search(
        r'على\s*كم|\bبكم\b|كم\s*؟|\bكام\b|سعرها\s*كم|السعر\s*كم|شو\s*سعر|ما\s*هو\s*السعر',
        t, re.IGNORECASE,
    ))


def _wa_direction(currency):
    """اتجاه الحوالة حسب العملة: د ل (من مكتبنا إلى مكتب الزاجل) = صادر/دائن · ج م = وارد/مدين."""
    return "صادر" if (currency or "").strip() == "د ل" else "وارد"


def _parse_wa_message(text):
    if not text:
        return None, None, None, None, "", "تحويل"
    # strip tashkeel (diacritics), tatweel, markdown decorations
    t = re.sub(r'[ً-ْٰـ]', '', text)
    if _wa_is_summary_line(t) or _wa_is_question_line(t):
        return None, None, None, None, "", "تحويل"
    t = t.replace('،', '.')
    t = re.sub(r'[*_☆★#`~^=|]', ' ', t)
    t = re.sub(r'\s+', ' ', t)

    amount = None
    exchange_rate = None
    commission = None
    currency = None
    phone_number = ""
    transfer_type = "تحويل"

    if re.search(r'ليبى|ليبي|دينار|LYD|د\.?\s?ل|🇱🇾', t, re.IGNORECASE):
        currency = "د ل"
    elif re.search(r'مصري|جنيه|EGP|ج\.?\s?م|🇪🇬|\bEG\b', t, re.IGNORECASE):
        currency = "ج م"

    if re.search(r'فودافون', t):
        transfer_type = "فودافون كاش"
    elif re.search(r'انستا', t, re.IGNORECASE):
        transfer_type = "انستا كاش"
    elif 'محفظة' in t:
        transfer_type = "محفظة"

    # strip mentions BEFORE phone extraction (mentions are not phones)
    t_nomention = re.sub(r'@\d{6,}', ' ', t)

    phone_matches = re.findall(r'(?<!\d)(01\d{9}|09\d{9}|0\d{9})(?!\d)', t_nomention)
    if phone_matches:
        phone_number = max(phone_matches, key=len)
        if len(phone_number) == 9:
            phone_number = '0' + phone_number

    # استنتاج العملة من دلائل القرينة حين لا تُذكر صراحة:
    # رقم مصري (01x) يثبت الحوالة لمصر · رقم ليبي (09x) يثبت الحوالة لليبيا · كلمات مصرية (فودافون/انستا) أو ليبية
    if not currency:
        if phone_number.startswith("01"):
            currency = "ج م"
        elif phone_number.startswith("09"):
            currency = "د ل"
        elif re.search(r'فودافون|فودافـون|انستا|instapay|امان', t, re.IGNORECASE):
            currency = "ج م"
        elif re.search(r'ليبيانا|البريد\s*الليبي|محفظة\s*ليبية|ليبي\s*كاش', t, re.IGNORECASE):
            currency = "د ل"

    cleaned = re.sub(r'(?<!\d)(01\d{9}|09\d{9}|0\d{9})(?!\d)', ' ', t_nomention)
    cleaned = re.sub(r'@\d{6,}', ' ', cleaned)

    def _num(s):
        s = s.strip().replace(',', '')
        if re.fullmatch(r'\d{1,3}\.\d{3}', s):
            return float(s.replace('.', ''))
        return float(s.replace(',', ''))

    for pat in (r'(?:القيمه|القيمة|المبلغ|مبلغ|بلغ)\s*:?\s*《?\s*([\d.,]+)',
                r'([\d.,]+)\s*(?:د\.?\s?ل|ج\.?\s?م|جنيه|دينار|LYD|EGP)'):
        m = re.search(pat, cleaned, re.IGNORECASE)
        if m:
            try:
                amount = _num(m.group(1))
                break
            except ValueError:
                pass

    if amount is None:
        for n in re.findall(r'\d[\d.,]*', cleaned):
            try:
                v = _num(n)
                digits = re.sub(r'\D', '', n)
                dec = re.search(r'[.,]\d{1,2}$', n)
                if dec:
                    continue
                if len(digits) >= 3 and v >= 100 and v < 1e12:
                    amount = v
                    break
            except ValueError:
                pass

    rm = re.search(r'(?:سعر\s*(?:الصرف)?|rate)\s*:?\s*(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{1,2})?|\d+[.,]\d{1,2})', cleaned, re.IGNORECASE)
    if not rm:
        rm = re.search(r'(?<![\d.,])(\d+[.,]\d{1,2})(?![\d.,])', cleaned)
    if rm:
        try:
            exchange_rate = float(rm.group(1).replace(',', '.'))
        except ValueError:
            pass

    cm = re.search(r'عمول[هة]\s*:?\s*([\d.]+)', cleaned)
    if cm:
        try:
            commission = float(cm.group(1).replace(',', '.'))
        except ValueError:
            pass

    return amount, exchange_rate, commission, currency, phone_number, transfer_type


_PARSER_RULES_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "parser_rules.json")


def _norm_learn_key(text):
    import re
    if not text:
        return ""
    t = re.sub(r'[ً-ْٰـ]', '', text)
    t = re.sub(r'[*_☆★#`~^=|]', ' ', t)
    t = re.sub(r'\s+', ' ', t).strip().lower()
    return t


def _load_parser_rules():
    try:
        with open(_PARSER_RULES_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_parser_rule(text, amount, rate, commission, currency, phone, ttype):
    key = _norm_learn_key(text)
    if not key or len(key) < 8:
        return
    rules = _load_parser_rules()
    entry = {}
    if amount not in (None, ""):
        entry["amount"] = float(amount)
    if rate not in (None, ""):
        entry["rate"] = float(rate)
    if commission not in (None, ""):
        entry["commission"] = float(commission)
    if currency:
        entry["currency"] = currency
    if phone:
        entry["phone"] = phone
    if ttype:
        entry["ttype"] = ttype
    if not entry:
        return
    rules[key] = entry
    with open(_PARSER_RULES_PATH, "w", encoding="utf-8") as f:
        json.dump(rules, f, ensure_ascii=False, indent=0)


def _apply_learned_rule(text, amount, rate, commission, currency, phone, ttype):
    key = _norm_learn_key(text)
    if not key:
        return amount, rate, commission, currency, phone, ttype
    entry = _load_parser_rules().get(key)
    if not entry:
        return amount, rate, commission, currency, phone, ttype
    if amount in (None, "") and entry.get("amount") is not None:
        amount = entry["amount"]
    if rate in (None, "") and entry.get("rate") is not None:
        rate = entry["rate"]
    if commission in (None, "") and entry.get("commission") is not None:
        commission = entry["commission"]
    if not currency and entry.get("currency"):
        currency = entry["currency"]
    if not phone and entry.get("phone"):
        phone = entry["phone"]
    if ttype == "تحويل" and entry.get("ttype"):
        ttype = entry["ttype"]
    return amount, rate, commission, currency, phone, ttype


def _parse_wa_message_learned(text):
    amount, rate, commission, currency, phone, ttype = _parse_wa_message(text)
    return _apply_learned_rule(text, amount, rate, commission, currency, phone, ttype)

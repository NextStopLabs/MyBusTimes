from django.shortcuts import render
from django.contrib.auth import authenticate, login
from django.shortcuts import render, redirect
from django.contrib.auth.forms import AuthenticationForm
from django.http import JsonResponse
from django.core.validators import validate_ipv46_address
from django.core.exceptions import ValidationError
from django.contrib.auth.decorators import login_required

from fleet.views import operator
from .forms import AdForm, LiveryForm, VehicleForm
from .models import CustomModel
from tickets.models import Ticket
from main.models import CustomUser, badge, ad, featureToggle, BannedIps, MBTTeam, BanType
from main.models import Device, DeviceBan
from main import moderation
from fleet.models import liverie, fleet, vehicleType, MBTOperator
import requests
from django.template.loader import render_to_string
from django.db.models import Q
from django.shortcuts import get_object_or_404
from apply.models import Application
from messaging.models import Chat, ChatMember
from django.core.mail import send_mail
from django.conf import settings
import subprocess
import logging
from django.apps import apps
from django.utils import timezone
from datetime import timedelta
from main.models import CustomUser as User
from django.contrib import messages
from django.db.models.functions import TruncDate
from django.db.models import Count
from simple_history.utils import get_history_model_for_model
import json
from django.forms.models import model_to_dict
from django.urls import reverse, NoReverseMatch
from simple_history import utils
from simple_history.models import HistoricalRecords
from django.db.models import ManyToManyField, ForeignKey
from django.core.management import call_command
from django.http import FileResponse, HttpResponseForbidden
from django.views.decorators.http import require_POST
from django.core.mail import EmailMessage
import zipfile
import tempfile
import os
import threading
import time
import shutil
from io import BytesIO
from django.core.cache import cache

# Simple in-memory resync task tracker. Keyed by thread_id.
RESYNC_TASKS = {}
RESYNC_LOCK = threading.Lock()
POSTS_PER_PAGE = 100

MAX_HISTORY_ROWS_PER_MODEL = 1000


def clear_feature_toggle_cache(feature_name=None):
    cache.delete('ad_feature_flags')
    cache.delete('feature_toggle_flags')
    if feature_name:
        cache.delete(f'feature_toggle_state:{feature_name}')

def has_permission(user, perm_name):
    from .permissions import has_perm as _has_perm

    return _has_perm(user, perm_name)


def staff_perm_names(user):
    from .permissions import get_user_perm_names

    return get_user_perm_names(user)


USER_ACTION_TABS = ("user", "moderation", "alts")

ACTION_TAB_MAP = {
    "add_note": "user",
    "warn_user": "moderation",
    "clear_warnings": "moderation",
    "refresh_alts": "alts",
    "dismiss_alt": "alts",
    "flag_ip_shared": "alts",
    "unflag_ip_shared": "alts",
    "ban_device": "moderation",
    "unban_device": "moderation",
    "ban_user_devices": "moderation",
    "ip_ban": "moderation",
    "ip_unban": "moderation",
    "ip_unban_all": "moderation",
    "ban_user": "moderation",
    "unban_user": "moderation",
    "toggle_active": "moderation",
    "update_feature_bans": "moderation",
    "add_badge": "user",
    "remove_badge": "user",
    "toggle_badge_public": "user",
    "save_admin_notes": "user",
}

# Old 8-tab names (?tab=timeline etc.) still map somewhere sensible.
LEGACY_TAB_MAP = {
    "timeline": "user",
    "warnings": "user",
    "linked": "alts",
    "devices": "moderation",
    "network": "moderation",
    "actions": "moderation",
    "activity": "user",
    "profile": "user",
}


def _user_actions_url(user_id, action=None, requested_tab=None):
    if requested_tab in USER_ACTION_TABS:
        tab = requested_tab
    elif requested_tab in LEGACY_TAB_MAP:
        tab = LEGACY_TAB_MAP[requested_tab]
    else:
        tab = ACTION_TAB_MAP.get(action, "user")
    return f"/admin/user/{user_id}/actions/?tab={tab}"

@require_POST
def gdpr_export_download(request, user_id):
    if not has_permission(request.user, 'user_data_export'):
        return HttpResponseForbidden()

    user = get_object_or_404(User, pk=user_id)
    zip_path = run_gdpr_export(user)
    tmp_dir = os.path.dirname(zip_path)

    try:
        with open(zip_path, "rb") as f:
            response = FileResponse(
                BytesIO(f.read()),
                as_attachment=True,
                filename=f"gdpr_{user.username}.zip",
            )
    except OSError:
        logger.exception("Failed to read GDPR export zip for user %s", user.id)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return HttpResponse("Failed to generate export", status=500)

    shutil.rmtree(tmp_dir, ignore_errors=True)
    return response

@require_POST
def gdpr_export_email(request, user_id):
    if not has_permission(request.user, 'user_data_email'):
        return HttpResponseForbidden()

    user = get_object_or_404(User, pk=user_id)
    zip_path = run_gdpr_export(user)
    tmp_dir = os.path.dirname(zip_path)

    body = f"""Hello {user.username},

Please find attached a copy of the personal data we currently hold about your MyBusTimes account.

This information is being provided in response to your FOIR / GDPR request and reflects the data associated with your account at the time this export was generated.

If you believe any of the information is inaccurate, incomplete, or if you have any questions regarding this export, please contact us at:

support@mybustimes.cc

Kind regards,
MyBusTimes Team

MyBusTimes
https://mybustimes.cc
This is an automated message sent from a no-reply address.
"""

    email = EmailMessage(
        subject="Your MyBusTimes FOIR / GDPR Data Export",
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[user.email],
    )

    email.attach_file(zip_path)
    try:
        email.send(fail_silently=False)
    except Exception:
        logger.exception("Failed to send GDPR export email to user %s", user.id)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return HttpResponse("Failed to send export email", status=500)

    shutil.rmtree(tmp_dir, ignore_errors=True)

    return redirect("update-user", user.id)

def run_gdpr_export(user):
    tmp_dir = tempfile.mkdtemp(prefix="gdpr_")

    try:
        call_command(
            "gdpr_scrape",
            email=user.email,
            output_dir=tmp_dir,
            deep=True,
            include_files=True,
        )
    except Exception:
        logger.exception("gdpr_scrape failed for user %s", user.id)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    zip_path = os.path.join(tmp_dir, f"gdpr_user_{user.pk}.zip")

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for root, _, files in os.walk(tmp_dir):
            for f in files:
                full_path = os.path.join(root, f)
                if full_path == zip_path:
                    continue
                arcname = os.path.relpath(full_path, tmp_dir)
                zipf.write(full_path, arcname)

    return zip_path

def permission_denied(request):
    return render(request, 'now-access.html')

def get_changes(entry):
    prev = entry.prev_record
    if not prev:
        print(f"[NO PREV] entry={entry}")
        return None
    try:
        diff = entry.diff_against(prev)
    except Exception as e:
        print("diff_against failed:", e)
        return None

    # Filter out IP address fields from changes
    changes = [(c.field, c.old, c.new) for c in diff.changes if 'ip' not in c.field.lower()]
    print(f"[CHANGES] {entry} -> {changes}")
    return changes


def _get_historical_model_choices():
    historical_models = []
    model_lookup = {}

    for model in apps.get_models():
        try:
            get_history_model_for_model(model)
        except Exception:
            continue

        label = f"{model._meta.app_label}.{model._meta.model_name}"
        historical_models.append((label, model._meta.verbose_name.title()))
        model_lookup[label] = model

    historical_models.sort(key=lambda item: item[1])
    return historical_models, model_lookup


def _apply_operator_filter(qs, model, operator):
    model_fields = {field.name: field for field in model._meta.get_fields()}

    fk_field = next(
        (
            name
            for name, field in model_fields.items()
            if isinstance(field, ForeignKey) and field.related_model == MBTOperator
        ),
        None,
    )
    if fk_field:
        return qs.filter(**{f"{fk_field}_id": operator.id})

    m2m_field = next(
        (
            name
            for name, field in model_fields.items()
            if isinstance(field, ManyToManyField) and field.related_model == MBTOperator
        ),
        None,
    )
    if m2m_field:
        live_ids = model.objects.filter(**{f"{m2m_field}__id": operator.id}).values_list("id", flat=True)
        return qs.filter(id__in=live_ids)

    return None


def user_activity_view(request):
    """Staff Logs page - shows custom moderation logs (not django-simple-history).

    Sources:
      - events:   moderation.ModEvent (site/ip/device/feature bans + unbans,
                  warnings, word hits, alt links, notes)
      - bans:     moderation.Ban
      - warnings: moderation.Warning
    """
    from django.core.paginator import Paginator
    from moderation.models import Ban, Warning, ModEvent

    if not has_permission(request.user, 'user_view'):
        return redirect('/admin/permission-denied/')

    query_username = request.GET.get("username", "").strip()
    log_type = request.GET.get("type", "events").strip().lower() or "events"
    if log_type not in ("events", "bans", "warnings"):
        log_type = "events"
    action = request.GET.get("action", "").strip()
    page_size = request.GET.get("page_size", "50").strip()

    try:
        page_size = max(10, min(int(page_size), 100))
    except (TypeError, ValueError):
        page_size = 50

    query_string = request.GET.copy()
    query_string.pop("page", None)
    query_string = query_string.urlencode()

    # Choices for the filter dropdowns.
    log_type_choices = (
        ("events", "Moderation events"),
        ("bans", "Bans"),
        ("warnings", "Warnings"),
    )
    if log_type == "bans":
        action_choices = [(k, lbl) for k, lbl in Ban.KIND_CHOICES]
    elif log_type == "events":
        action_choices = list(ModEvent.ACTION_CHOICES)
    else:
        action_choices = []

    valid_actions = {v for v, _ in action_choices}
    if action not in valid_actions:
        action = ""

    page_obj = None
    status_label = ""

    if log_type == "bans":
        qs = Ban.objects.all().select_related("user", "created_by", "lifted_by")
        can_view_ip = has_permission(request.user, 'ip_view')
        if query_username:
            if can_view_ip:
                qs = qs.filter(
                    Q(user__username__icontains=query_username)
                    | Q(ip_address__icontains=query_username)
                    | Q(fingerprint__icontains=query_username)
                    | Q(reason__icontains=query_username)
                )
            else:
                qs = qs.filter(
                    Q(user__username__icontains=query_username)
                    | Q(reason__icontains=query_username)
                )
        if action:
            qs = qs.filter(kind=action)
        qs = qs.order_by("-created_at")
        paginator = Paginator(qs, page_size)
        page_obj = paginator.get_page(request.GET.get("page", 1))
        status_label = f"{paginator.count} ban(s)"
        if query_username:
            status_label += f" matching '{query_username}'"

    elif log_type == "warnings":
        qs = Warning.objects.all().select_related("user", "created_by", "word", "triggered_ban")
        if query_username:
            qs = qs.filter(
                Q(user__username__icontains=query_username)
                | Q(reason__icontains=query_username)
                | Q(matched_text__icontains=query_username)
            )
        qs = qs.order_by("-created_at")
        paginator = Paginator(qs, page_size)
        page_obj = paginator.get_page(request.GET.get("page", 1))
        status_label = f"{paginator.count} warning(s)"
        if query_username:
            status_label += f" matching '{query_username}'"

    else:
        qs = ModEvent.objects.all().select_related("subject", "actor", "ban", "warning")
        if query_username:
            if has_permission(request.user, 'ip_view'):
                qs = qs.filter(
                    Q(subject__username__icontains=query_username)
                    | Q(actor__username__icontains=query_username)
                    | Q(details__icontains=query_username)
                    | Q(ip_address__icontains=query_username)
                )
            else:
                qs = qs.filter(
                    Q(subject__username__icontains=query_username)
                    | Q(actor__username__icontains=query_username)
                    | Q(details__icontains=query_username)
                )
        if action:
            qs = qs.filter(action=action)
        qs = qs.order_by("-created_at")
        paginator = Paginator(qs, page_size)
        page_obj = paginator.get_page(request.GET.get("page", 1))
        status_label = f"{paginator.count} event(s)"
        if action:
            status_label += f" · {action}"
        if query_username:
            status_label += f" matching '{query_username}'"

    # Best-effort exact user match for the header badge / suggestions.
    selected_user = None
    if query_username:
        try:
            selected_user = User.objects.get(username=query_username)
        except User.DoesNotExist:
            selected_user = User.objects.filter(username__icontains=query_username).first()

    return render(request, "user_activity.html", {
        "selected_user": selected_user,
        "query_username": query_username,
        "log_type": log_type,
        "log_type_choices": log_type_choices,
        "action": action,
        "action_choices": action_choices,
        "page_size": page_size,
        "query_string": query_string,
        "status_label": status_label or "Moderation logs",
        "page_obj": page_obj,
        "can_view_ip": has_permission(request.user, 'ip_view'),
        # Kept for backwards-compat with old template refs (no longer used).
        "selected_operator": None,
        "operators": [],
        "selected_model": "",
        "selected_model_obj": None,
        "selected_model_label": "",
        "selected_scope": "",
        "historical_models": [],
        "has_filters": True,
        "page_results": getattr(page_obj, "object_list", []),
    })

@login_required(login_url='/admin/login/')
def appeal_reviews_view(request):
    """Staff Portal tab for reviewing in-site ban appeals.

    Gated by the ``appeal_review`` permission (reserved for leadership).
    Approving lifts the appellant's active site bans via the
    shared ``moderation.services.decide_appeal`` helper.
    """
    if not has_permission(request.user, 'appeal_review'):
        return redirect('/admin/permission-denied/')

    from moderation.models import BanAppeal

    if request.method == 'POST':
        from moderation import services as _mod
        appeal = get_object_or_404(
            BanAppeal.objects.select_related('user', 'ban'),
            pk=request.POST.get('appeal_id'),
        )
        decision = (request.POST.get('decision') or '').strip().lower()
        note = (request.POST.get('decision_note') or '').strip()
        try:
            ok, message = _mod.decide_appeal(appeal, decision, actor=request.user, note=note)
        except Exception:
            logger.exception('Failed to decide appeal %s', appeal.pk)
            messages.error(request, 'Something went wrong deciding the appeal.')
            return redirect('appeal-reviews')
        if ok:
            messages.success(request, message)
        else:
            messages.error(request, message)
        return redirect('appeal-reviews')

    pending = list(
        BanAppeal.objects.filter(status=BanAppeal.STATUS_PENDING)
        .select_related('user', 'ban', 'decided_by')
        .order_by('created_at')[:100]
    )
    decided = list(
        BanAppeal.objects.exclude(status=BanAppeal.STATUS_PENDING)
        .select_related('user', 'ban', 'decided_by')
        .order_by('-decided_at', '-created_at')[:50]
    )
    return render(request, 'appeals.html', {
        'pending': pending,
        'decided': decided,
        'can_view_ip': has_permission(request.user, 'ip_view'),
    })


@login_required(login_url='/admin/login/')
def live_activity_view(request):
    if not has_permission(request.user, 'admin_dash'):
        return redirect('/admin/permission-denied/')

    cutoff = timezone.now() - timedelta(minutes=15)
    active_users_qs = User.objects.filter(last_active__gte=cutoff, is_active=True).order_by('-last_active')
    active_users = list(active_users_qs[:500])  # limit to avoid huge pages
    can_view_ip = has_permission(request.user, 'ip_view')
    # attach masked_last_ip to each user for safe display in template.
    # Without ip_view no IP (not even masked) is exposed.
    for u in active_users:
        last_ip = getattr(u, 'last_ip', None)
        if last_ip and can_view_ip:
            try:
                parts = last_ip.split('.')
                if len(parts) == 4:
                    masked = f"{parts[0]}.{parts[1]}.xxx.xxx"
                else:
                    masked = last_ip
            except Exception:
                masked = last_ip
        else:
            masked = None
        setattr(u, 'masked_last_ip', masked)
    active_count = active_users_qs.count()

    recent_signups = User.objects.filter(date_joined__gte=timezone.now() - timedelta(hours=24)).order_by('-date_joined')[:100]

    open_tickets = list(
        Ticket.objects.filter(status='open')
        .select_related('user', 'ticket_type')
        .order_by('-created_at')[:100]
    )

    # Active chats with member counts
    chat_member_counts = (
        Chat.objects
        .annotate(member_count=Count('chatmember'))
        .filter(member_count__gt=0)
        .order_by('-member_count')[:100]
    )

    return render(request, 'live_activity.html', {
        'active_users': active_users,
        'active_count': active_count,
        'recent_signups': recent_signups,
        'open_tickets': open_tickets,
        'active_chats': chat_member_counts,
        'cutoff': cutoff,
        'can_view_ip': can_view_ip,
    })

@login_required(login_url='/admin/login/')
def live_activity_api(request):
    if not has_permission(request.user, 'user_view'):
        return JsonResponse({'error': 'permission_denied'}, status=403)

    can_view_ip = has_permission(request.user, 'ip_view')

    cutoff = timezone.now() - timedelta(minutes=15)
    # Build base queryset and prefetch related fields to avoid per-user queries
    base_qs = (
        User.objects.filter(last_active__gte=cutoff, is_active=True)
        .select_related('mbt_team')
        .prefetch_related('badges')
        .order_by('-last_active')
    )

    # slice then evaluate once
    users_list = list(base_qs[:500])
    active_count = base_qs.count()

    recent_signups_qs = User.objects.filter(date_joined__gte=timezone.now() - timedelta(hours=24)).order_by('-date_joined')[:100]
    open_tickets_qs = (
        Ticket.objects.filter(status='open')
        .select_related('user', 'ticket_type')
        .order_by('-created_at')[:100]
    )

    # Batch fetch banned IPs for the set of last_ip values to avoid N queries
    # (only for staff allowed to see IPs).
    last_ips = {u.last_ip for u in users_list if getattr(u, 'last_ip', None)} if can_view_ip else set()
    banned_qs = BannedIps.objects.filter(ip_address__in=last_ips).select_related('related_user') if last_ips else []
    ip_to_bans = {}
    for b in banned_qs:
        ip_to_bans.setdefault(b.ip_address, []).append(b)

    active_users = []
    for u in users_list:
        last_ip = getattr(u, 'last_ip', None)
        bans_for_ip = ip_to_bans.get(last_ip, []) if last_ip and can_view_ip else []
        ip_bans_list = [
            {
                'ip_address': b.ip_address,
                'reason': getattr(b, 'reason', None),
                'related_user_id': getattr(b, 'related_user_id', None),
                'banned_at': getattr(b, 'banned_at', None).isoformat() if getattr(b, 'banned_at', None) else None,
            }
            for b in bans_for_ip
        ] if can_view_ip else []

        ip_bans_exist = bool(bans_for_ip)
        ip_bans_for_user = any((getattr(b, 'related_user_id', None) == u.id) for b in bans_for_ip)
        ip_flag = ip_bans_exist and (not getattr(u, 'banned', False) or not ip_bans_for_user)

        # compute masked IP once (only for staff with ip_view)
        if last_ip and can_view_ip:
            try:
                parts = last_ip.split('.')
                masked_ip = f"{parts[0]}.{parts[1]}.xxx.xxx" if len(parts) == 4 else last_ip
            except Exception:
                masked_ip = last_ip
        else:
            masked_ip = None

        # badges are prefetched
        badges = [getattr(b, 'badge_name', None) for b in u.badges.all()] if hasattr(u, 'badges') else []

        active_users.append({
            'id': u.id,
            'username': u.username,
            'email': u.email,
            'last_active': u.last_active.isoformat() if u.last_active else None,
            'last_ip': last_ip if can_view_ip else None,
            'masked_last_ip': masked_ip,
            'is_staff': u.is_staff,
            'is_active': u.is_active,
            'is_superuser': u.is_superuser,
            'banned': getattr(u, 'banned', False),
            'badges': badges,
            'team': (u.mbt_team.name if getattr(u, 'mbt_team', None) else None),
            'ip_flag': ip_flag if can_view_ip else False,
            'ip_bans': ip_bans_list,
        })

    recent_signups = [
        {'id': s.id, 'username': s.username, 'date_joined': s.date_joined.isoformat()}
        for s in recent_signups_qs
    ]

    open_tickets = [
        {
            'id': t.id,
            'title': f"Ticket #{t.id}" + (f" · {t.ticket_type.type_name}" if getattr(t, 'ticket_type', None) else ""),
            'ticket_type': getattr(t.ticket_type, 'type_name', None) if getattr(t, 'ticket_type_id', None) else None,
            'user': (t.user.username if t.user else t.sender_email) if hasattr(t, 'user') else None,
            'created_at': t.created_at.isoformat() if t.created_at else None,
            'priority': getattr(t, 'priority', None),
        }
        for t in open_tickets_qs
    ]

    return JsonResponse({
        'cutoff': cutoff.isoformat(),
        'active_count': active_count,
        'active_users': active_users,
        'recent_signups': recent_signups,
        'open_tickets': open_tickets,
    })


@login_required(login_url='/admin/login/')
def user_search_api(request):
    if not has_permission(request.user, 'user_view'):
        return redirect('/admin/permission-denied/')

    q = request.GET.get('q', '').strip()
    results = []
    can_view_ip = has_permission(request.user, 'ip_view')
    if q:
        # allow searching by username, email, and - only with ip_view - IP address
        if can_view_ip:
            qs = User.objects.filter(
                Q(username__icontains=q) | Q(email__icontains=q) | Q(last_ip__icontains=q)
            ).order_by('username')[:200]
        else:
            qs = User.objects.filter(
                Q(username__icontains=q) | Q(email__icontains=q)
            ).order_by('username')[:200]
        for u in qs:
            masked_ip = None
            last_ip = getattr(u, 'last_ip', None)
            if last_ip and can_view_ip:
                # mask IPv4/IPv6 for safe display
                if ':' in last_ip:
                    parts = last_ip.split(':')
                    masked_ip = ':'.join(parts[:2]) + ':…'
                else:
                    parts = last_ip.split('.')
                    if len(parts) == 4:
                        masked_ip = '.'.join(parts[:3]) + '.x'
                    else:
                        masked_ip = last_ip
            results.append({
                'id': u.id,
                'username': u.username,
                'email': getattr(u, 'email', None),
                'last_active': u.last_active.isoformat() if getattr(u, 'last_active', None) else None,
                'last_ip': last_ip if can_view_ip else None,
                'masked_last_ip': masked_ip,
                'is_staff': bool(getattr(u, 'is_staff', False)),
                'banned': bool(getattr(u, 'banned', False)),
                'ip_flag': False,
                'is_active': bool(getattr(u, 'is_active', True)),
            })

    return JsonResponse({'results': results})


from datetime import datetime
from main.models import BannedIps, StripeSubscription 

@login_required(login_url='/admin/login/')
def user_actions_view(request, user_id):
    if not has_permission(request.user, 'user_view'):
        return redirect('/admin/permission-denied/')

    target = get_object_or_404(User, id=user_id)

    can_ban = has_permission(request.user, 'user_ban')
    can_unban = has_permission(request.user, 'user_unban')
    can_view_ip = has_permission(request.user, 'ip_view')
    can_ip_ban = has_permission(request.user, 'ip_ban')
    can_ip_unban = has_permission(request.user, 'ip_unban')
    can_review_appeals = has_permission(request.user, 'appeal_review')
    can_edit_user = has_permission(request.user, 'user_edit')
    # Data for UI
    badges = target.badges.all()
    all_badges = badge.objects.all()
    active_ban_type_ids = set(target.banned_from.values_list('id', flat=True))
    ban_type_options = [
        {
            'id': ban_type.id,
            'name': ban_type.name,
            'label': str(ban_type),
            'active': ban_type.id in active_ban_type_ids,
        }
        for ban_type in BanType.objects.all().order_by('name')
    ]
    active_feature_bans = [option for option in ban_type_options if option['active']]
    tickets = Ticket.objects.filter(user=target).order_by('-created_at')
    stripe_sub = None
    try:
        stripe_sub = StripeSubscription.objects.filter(user=target).last()
    except Exception:
        stripe_sub = None
    # Banned IPs related to this user. Hidden entirely without ip_view.
    raw_banned_ips = BannedIps.objects.filter(related_user=target).order_by('-banned_at') if can_view_ip else []
    banned_ips = []
    for b in raw_banned_ips:
        ip_addr = getattr(b, 'ip_address', None)
        masked = None
        if ip_addr:
            try:
                parts = ip_addr.split('.')
                if len(parts) == 4:
                    masked = f"{parts[0]}.{parts[1]}.xxx.xxx"
                else:
                    masked = ip_addr
            except Exception:
                masked = ip_addr
        banned_ips.append({
            'id': getattr(b, 'id', None),
            'ip_address': masked,  # Only expose masked version
            'masked_ip': masked,
            'reason': getattr(b, 'reason', None),
            'banned_at': getattr(b, 'banned_at', None),
            'related_user_id': getattr(b, 'related_user_id', None),
        })

    # Try to fetch up to 20 recent forum messages from common model names.
    # Account for forum apps that store author as a username string (Post) or a FK (user).
    forum_messages = []
    for candidate in ("Post", "ForumPost", "Comment", "Message", "ThreadMessage"):
        try:
            Model = apps.get_model("forum", candidate)
        except LookupError:
            continue

        # prefer a user FK
        field_names = {f.name for f in Model._meta.get_fields()}
        qs = None
        if 'user' in field_names:
            qs = Model.objects.filter(user=target)
        elif 'author' in field_names:
            # many forum Post models store author as username string
            qs = Model.objects.filter(author=target.username)
        elif 'created_by' in field_names:
            # fallback: sometimes created_by stores username
            qs = Model.objects.filter(created_by=target.username)
        else:
            continue

        try:
            raw_msgs = list(qs.order_by("-created_at")[:20])
        except Exception:
            continue

        # Map model instances -> plain dicts so template won't crash on missing attributes
        def _msg_dict(m):
            # body candidates
            body = getattr(m, "content", None) or getattr(m, "body", None) or getattr(m, "text", None) or ""
            title = getattr(m, "title", None) or getattr(m, "subject", None) or None
            thread = getattr(m, "thread", None)
            thread_title = getattr(thread, "title", None) if thread else None
            # fallback title if still empty
            if not title:
                title = (body[:80] + "…") if body else "Message"

            # Provide both 'title' and 'subject' keys and a 'thread' mapping so templates
            # that reference m.subject or m.thread.title won't crash.
            thread_obj = {"title": thread_title} if thread_title else None

            return {
                "title": title,
                "subject": title,
                "created_at": getattr(m, "created_at", None),
                "thread_title": thread_title,
                "thread": thread_obj,
                "body": body,
                "excerpt": (body[:200] + "…") if body and len(body) > 200 else body,
            }

        forum_messages = [_msg_dict(m) for m in raw_msgs]
        break

    if request.method == "POST":
        action = request.POST.get("action")
        # toggle active/inactive: deactivating needs user_ban, reactivating needs user_unban
        if action == "toggle_active":
            if target.is_active and not can_ban:
                return redirect('/admin/permission-denied/')
            if not target.is_active and not can_unban:
                return redirect('/admin/permission-denied/')
            target.is_active = not target.is_active
            target.save()
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))

        # Normal account ban (sets user.banned and banned_date/reason)
        if action == "ban_user":
            if not can_ban:
                return redirect('/admin/permission-denied/')
            # Prevent admins from banning their own account
            if request.user.id == target.id:
                messages.error(request, "You cannot ban your own account.")
                return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
            reason = request.POST.get("ban_reason", "").strip() or None
            until = request.POST.get("ban_until")
            duration_days = request.POST.get("ban_duration_days")
            try:
                if until:
                    until_dt = timezone.make_aware(datetime.fromisoformat(until))
                else:
                    until_dt = None
            except Exception:
                until_dt = None
            try:
                days = int(duration_days) if duration_days else None
            except (TypeError, ValueError):
                days = None
            if until_dt is None and days:
                from datetime import timedelta as _td
                until_dt = timezone.now() + _td(days=days)
            try:
                from moderation import services as _mod
                _mod.ban_user(target, reason=reason or "", expires_at=until_dt,
                             actor=request.user, source="manual")
            except Exception:
                target.banned = True
                target.banned_reason = reason
                target.banned_date = until_dt
                target.save()
                moderation.invalidate_user_ban_cache(target)
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))

        # IP ban: ban last_ip (timed if ban_until/ban_duration_days given,
        # else permanent) and set user as banned to match.
        # Works without ip_view: the address itself is never rendered, the
        # ban is placed server-side from target.last_ip.
        if action == "ip_ban":
            if not can_ip_ban:
                return redirect('/admin/permission-denied/')
            # Prevent admins from IP-banning their own account
            if request.user.id == target.id:
                messages.error(request, "You cannot IP-ban your own account.")
                return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
            reason = request.POST.get("ban_reason", "").strip() or None
            last_ip = getattr(target, "last_ip", None)
            until = request.POST.get("ban_until")
            duration_days = request.POST.get("ban_duration_days")
            try:
                until_dt = timezone.make_aware(datetime.fromisoformat(until)) if until else None
            except Exception:
                until_dt = None
            try:
                days = int(duration_days) if duration_days else None
            except (TypeError, ValueError):
                days = None
            if last_ip:
                try:
                    from moderation import services as _mod
                    _mod.ban_ip_address(
                        last_ip, reason=reason or "", related_user=target,
                        actor=request.user, source="manual",
                        expires_at=until_dt, duration_days=days,
                    )
                except Exception:
                    try:
                        BannedIps.objects.update_or_create(
                            ip_address=last_ip,
                            defaults={
                                "reason": reason,
                                "related_user": target,
                            }
                        )
                        moderation.invalidate_ip_ban_cache(last_ip)
                    except Exception:
                        # ignore duplicate / validation errors
                        pass
            # mark user banned to match (same expiry; permanent when none given)
            far_future = timezone.make_aware(datetime(9999, 12, 31, 0, 0, 0))
            try:
                from moderation import services as _mod
                _mod.ban_user(
                    target, reason=reason or "",
                    expires_at=until_dt if (until_dt or days) else far_future,
                    duration_days=None if until_dt else days,
                    actor=request.user, source="manual",
                )
            except Exception:
                target.banned = True
                target.banned_reason = reason
                target.banned_date = far_future
                target.save()
                moderation.invalidate_user_ban_cache(target)
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Device ban: create a DeviceBan record for given fingerprint
        if action == "ban_device":
            if not has_permission(request.user, 'user_ban'):
                return redirect('/admin/permission-denied/')
            fingerprint = request.POST.get('fingerprint')
            reason = request.POST.get('ban_reason', '').strip() or None
            if fingerprint:
                try:
                    from moderation import services as _mod
                    _mod.ban_device(fingerprint, reason=reason or "",
                                    related_user=target, actor=request.user,
                                    source="manual")
                except Exception:
                    try:
                        DeviceBan.objects.update_or_create(
                            fingerprint=fingerprint,
                            defaults={
                                'reason': reason,
                                'related_user': target,
                                'active': True,
                            }
                        )
                        moderation.invalidate_device_ban_cache(fingerprint)
                    except Exception:
                        # ignore unexpected errors
                        pass
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Device ban every known device linked to this user
        if action == "ban_user_devices":
            if not has_permission(request.user, 'user_ban'):
                return redirect('/admin/permission-denied/')
            reason = request.POST.get('ban_reason', '').strip() or None
            try:
                from moderation import services as _mod
                _mod.ban_user_devices(target, reason=reason or "",
                                      actor=request.user, source="manual")
            except Exception:
                moderation.create_device_bans_for_user(target, reason=reason)
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Unban device: mark DeviceBan.active=False for given fingerprint
        if action == "unban_device":
            if not has_permission(request.user, 'user_unban'):
                return redirect('/admin/permission-denied/')
            fingerprint = request.POST.get('fingerprint')
            if fingerprint:
                try:
                    from moderation import services as _mod
                    _mod.unban_device(fingerprint, actor=request.user)
                except Exception:
                    try:
                        DeviceBan.objects.filter(fingerprint=fingerprint, active=True).update(active=False)
                        moderation.invalidate_device_ban_cache(fingerprint)
                    except Exception:
                        pass
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Unban user: clear banned flag and ban metadata
        if action == "unban_user":
            if not has_permission(request.user, 'user_unban'):
                return redirect('/admin/permission-denied/')
            try:
                from moderation import services as _mod
                _mod.unban_user(target, actor=request.user)
            except Exception:
                try:
                    target.banned = False
                    target.banned_reason = None
                    target.banned_date = None
                    target.save()
                    moderation.invalidate_user_ban_cache(target)
                except Exception:
                    pass
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))

        if action == "update_feature_bans":
            if request.user.id == target.id:
                messages.error(request, "You cannot change feature bans on your own account.")
                return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
            ban_type_ids = request.POST.getlist('banned_from')
            try:
                new_ids = {int(i) for i in ban_type_ids if str(i).strip()}
            except (TypeError, ValueError):
                new_ids = set()
            added = new_ids - active_ban_type_ids
            removed = active_ban_type_ids - new_ids
            if added and not has_permission(request.user, 'user_ban'):
                return redirect('/admin/permission-denied/')
            if removed and not has_permission(request.user, 'user_unban'):
                return redirect('/admin/permission-denied/')
            if not added and not removed and not (has_permission(request.user, 'user_ban') or has_permission(request.user, 'user_unban')):
                return redirect('/admin/permission-denied/')
            try:
                from moderation import services as _mod
                names = list(BanType.objects.filter(id__in=ban_type_ids).values_list('name', flat=True))
                _mod.set_feature_bans(target, names, actor=request.user)
            except Exception:
                target.banned_from.set(BanType.objects.filter(id__in=ban_type_ids))
            messages.success(request, "Feature bans updated.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))

        # Unban a single IP ban entry (by ban id)
        if action == "ip_unban":
            if not has_permission(request.user, 'ip_unban'):
                return redirect('/admin/permission-denied/')
            ban_id = request.POST.get('ban_id')
            try:
                if ban_id:
                    try:
                        from moderation import services as _mod
                        _mod.unban_ip(int(ban_id), actor=request.user)
                    except (TypeError, ValueError):
                        ip = BannedIps.objects.filter(id=ban_id).values_list('ip_address', flat=True).first()
                        BannedIps.objects.filter(id=ban_id).delete()
                        moderation.invalidate_ip_ban_cache(ip)
            except Exception:
                pass
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))

        # Unban all IPs related to this user
        if action == "ip_unban_all":
            if not has_permission(request.user, 'ip_unban'):
                return redirect('/admin/permission-denied/')
            try:
                from moderation import services as _mod
                for ban in _mod.user_active_bans(target):
                    if ban.kind == 'ip':
                        _mod.unban_ip(ban.pk, actor=request.user)
            except Exception:
                pass
            try:
                ips = list(BannedIps.objects.filter(related_user=target).values_list('ip_address', flat=True))
                BannedIps.objects.filter(related_user=target).delete()
                moderation.invalidate_ip_ban_cache(*ips)
            except Exception:
                pass
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # --- Unified moderation: warnings, notes, alt links -------------------
        # Issue warning points (auto-bans on threshold)
        if action == "warn_user":
            if not has_permission(request.user, 'user_ban'):
                return redirect('/admin/permission-denied/')
            try:
                from moderation import services as _mod
                points = int(request.POST.get('points') or 1)
                reason = request.POST.get('warn_reason', '').strip() or 'Manual warning'
                _warning, triggered = _mod.add_warning(
                    target, points=points, reason=reason, actor=request.user,
                )
                if triggered:
                    messages.warning(request, "Warning issued. Threshold reached - user auto-banned.")
                else:
                    messages.success(request, f"Warning issued (+{points}).")
            except Exception:
                messages.error(request, "Failed to issue warning.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Clear all active warnings
        if action == "clear_warnings":
            if not has_permission(request.user, 'user_unban'):
                return redirect('/admin/permission-denied/')
            try:
                from moderation import services as _mod
                count = _mod.clear_warnings(target, actor=request.user)
                messages.success(request, f"Cleared {count} warning(s).")
            except Exception:
                messages.error(request, "Failed to clear warnings.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Add a timeline note
        if action == "add_note":
            if not has_permission(request.user, 'user_edit'):
                return redirect('/admin/permission-denied/')
            try:
                from moderation import services as _mod
                note = request.POST.get('note', '').strip()
                if note:
                    _mod.log_event(subject=target, actor=request.user,
                                   action='note', details=note)
                    messages.success(request, "Note added to moderation timeline.")
            except Exception:
                messages.error(request, "Failed to add note.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Re-scan for linked (alt) accounts
        if action == "refresh_alts":
            if not has_permission(request.user, 'user_view'):
                return redirect('/admin/permission-denied/')
            try:
                from moderation import services as _mod
                found = _mod.find_alts(target)
                messages.success(request, f"Alt scan complete: {len(found)} candidate(s).")
            except Exception:
                messages.error(request, "Alt scan failed.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Dismiss a linked-account entry
        if action == "dismiss_alt":
            if not (has_permission(request.user, 'user_ban') or has_permission(request.user, 'user_unban')):
                return redirect('/admin/permission-denied/')
            try:
                from moderation.models import AltLink
                from moderation import services as _mod
                link_id = request.POST.get('link_id')
                if link_id:
                    AltLink.objects.filter(pk=link_id).update(dismissed=True)
                    _mod.log_event(subject=target, actor=request.user,
                                   action='alt_dismissed',
                                   details=f"Dismissed alt link {link_id}")
            except Exception:
                pass
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Flag an IP as shared/mobile (exempt from alt detection)
        if action == "flag_ip_shared":
            if not (has_permission(request.user, 'user_ban') or has_permission(request.user, 'ip_ban')):
                return redirect('/admin/permission-denied/')
            try:
                from moderation import services as _mod
                kind = (request.POST.get('kind') or 'mobile').strip() or 'mobile'
                note = (request.POST.get('note') or '').strip()
                # Prefer the shared IP(s) from the alt link itself, not either
                # user's current last_ip. The link detail/evidence holds the
                # actual common IP (e.g. "Shared IP(s): 162.158.33.192").
                ip_values = []
                link_id = (request.POST.get('link_id') or '').strip()
                if link_id:
                    try:
                        from moderation.models import AltLink
                        _link = AltLink.objects.filter(pk=link_id).first()
                        if _link is not None and _link.link_type == 'ip':
                            try:
                                ip_values = _mod.alt_link_ips(_link)
                            except Exception:
                                ip_values = []
                    except Exception:
                        ip_values = []
                if not ip_values:
                    posted = (request.POST.get('ip_address') or '').strip()
                    if posted:
                        # May be a comma/space-separated list from older forms.
                        ip_values = [p.strip() for p in posted.replace(',', ' ').split() if p.strip()]
                if not ip_values:
                    fallback = getattr(target, 'last_ip', None)
                    if fallback:
                        ip_values = [str(fallback).strip()]
                if ip_values:
                    flagged, failed = [], []
                    for ip_value in ip_values:
                        obj, created = _mod.mark_shared_ip(ip_value, kind=kind, note=note, actor=request.user)
                        if obj:
                            flagged.append(f"{obj.ip_address} ({obj.get_kind_display()})" if created else str(obj.ip_address))
                        else:
                            failed.append(ip_value)
                    if flagged:
                        if len(flagged) == 1:
                            messages.success(request, f"{flagged[0]} flagged as shared - future alt scans will ignore it, and old links were dismissed.")
                        else:
                            messages.success(request, f"{', '.join(flagged)} flagged as shared - future alt scans will ignore them, and old links were dismissed.")
                    if failed:
                        messages.error(request, f"Could not flag: {', '.join(failed)} (invalid address?).")
                else:
                    messages.error(request, "No IP address to flag.")
            except Exception:
                messages.error(request, "Failed to flag shared IP.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Remove a shared/mobile IP flag
        if action == "unflag_ip_shared":
            if not (has_permission(request.user, 'user_ban') or has_permission(request.user, 'ip_ban')):
                return redirect('/admin/permission-denied/')
            try:
                from moderation import services as _mod
                ip_value = (request.POST.get('ip_address') or '').strip()
                if ip_value and _mod.unmark_shared_ip(ip_value, actor=request.user):
                    messages.success(request, f"{ip_value} unflagged - it will count towards alt detection again.")
                else:
                    messages.error(request, "Could not unflag that IP.")
            except Exception:
                messages.error(request, "Failed to unflag shared IP.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        # Save admin notes
        if action == "save_admin_notes":
            if not has_permission(request.user, 'user_edit'):
                return redirect('/admin/permission-denied/')
            try:
                notes = request.POST.get('admin_notes', '').strip() or None
                target.admin_notes = notes
                target.save()
                messages.success(request, "Admin notes updated.")
            except Exception:
                messages.error(request, "Failed to update admin notes.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))

        # Add badge to user
        if action == "add_badge":
            if not has_permission(request.user, 'user_edit'):
                return redirect('/admin/permission-denied/')
            b_id = request.POST.get('badge_id')
            try:
                if b_id:
                    b = badge.objects.filter(id=b_id).first()
                    if b:
                        target.badges.add(b)
                        messages.success(request, f"Badge '{b.badge_name}' added.")
            except Exception:
                messages.error(request, "Failed to add badge.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))

        # Remove badge from user
        if action == "remove_badge":
            if not has_permission(request.user, 'user_edit'):
                return redirect('/admin/permission-denied/')
            b_id = request.POST.get('badge_id')
            try:
                if b_id:
                    b = badge.objects.filter(id=b_id).first()
                    if b:
                        target.badges.remove(b)
                        messages.success(request, f"Badge '{b.badge_name}' removed.")
            except Exception:
                messages.error(request, "Failed to remove badge.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))

        if action == "toggle_badge_public":
            if not has_permission(request.user, 'user_edit'):
                return redirect('/admin/permission-denied/')
            b_id = request.POST.get('badge_id')
            try:
                if b_id:
                    b = badge.objects.filter(id=b_id).first()
                    if b:
                        b.self_asign = not b.self_asign
                        b.save(update_fields=['self_asign'])
                        visibility = "publicly assignable" if b.self_asign else "admin only"
                        messages.success(request, f"Badge '{b.badge_name}' is now {visibility}.")
            except Exception:
                messages.error(request, "Failed to update badge visibility.")
            return redirect(_user_actions_url(user_id, action, request.POST.get("next_tab") or request.GET.get("tab")))
        
    print("badges:", badges)
    print("tickets:", tickets)
    print("stripe_sub:", stripe_sub)
    print("forum_messages:", forum_messages)

    admin_change_url = f"/api-admin/{target._meta.app_label}/{target._meta.model_name}/{target.pk}/change/"
    # Prepare a masked IP for display (avoid template-side method calls).
    # Without ip_view, expose nothing - not even a masked value.
    last_ip = getattr(target, 'last_ip', None)
    if last_ip and can_view_ip:
        try:
            parts = last_ip.split('.')
            if len(parts) == 4:
                masked_last_ip = f"{parts[0]}.{parts[1]}.xxx.xxx"
            else:
                masked_last_ip = last_ip
        except Exception:
            masked_last_ip = last_ip
    else:
        masked_last_ip = None
    # Devices associated with this user
    try:
        devices = Device.objects.filter(usages__user=target).distinct().order_by('-last_seen')
    except Exception:
        devices = Device.objects.filter(last_user=target).order_by('-last_seen')[:50]
    # Attach ban info to each device instance for template.
    # Device IPs are only exposed to staff with ip_view.
    try:
        devices = list(devices)
        active_bans = {
            b.fingerprint: b
            for b in DeviceBan.objects.filter(
                fingerprint__in=[d.fingerprint for d in devices],
                active=True,
            )
        }
        for d in devices:
            db = active_bans.get(d.fingerprint)
            d.is_banned = bool(db)
            d.ban_reason = db.reason if db else None
            if not can_view_ip and hasattr(d, 'last_ip'):
                d.last_ip = None
    except Exception:
        pass
    # --- Unified moderation context (single-user queries only) ---------------
    mod_warnings = []
    mod_warning_points = 0
    mod_threshold = 3
    mod_active_warning_count = 0
    mod_events = []
    mod_alts = []
    mod_active_bans = []
    mod_appeals = []
    shared_ips = []
    last_ip_shared = None
    try:
        from moderation import services as _mod
        mod_warnings = _mod.user_warnings(target, limit=50)
        mod_warning_points = _mod.active_warning_points(target)
        mod_threshold = _mod.warning_threshold()
        mod_active_warning_count = sum(1 for w in mod_warnings if w.is_active)
        mod_events = _mod.user_timeline(target, limit=50)
        mod_alts = _mod.user_alt_links(target, limit=20)
        mod_active_bans = _mod.user_active_bans(target)
        if can_review_appeals:
            try:
                from moderation.models import BanAppeal
                mod_appeals = list(BanAppeal.objects.filter(user=target).order_by('-created_at')[:10])
            except Exception:
                mod_appeals = []
        else:
            mod_appeals = []
    except Exception:
        pass
    # Shared/mobile IPs: which flagged IPs touch this user, and is their
    # current last_ip flagged? (Only queried when staff can see IPs.)
    can_manage_shared_ip = bool(can_ban or can_ip_ban)
    try:
        if can_view_ip:
            from moderation.models import SharedIP
            _user_ips = {str(getattr(target, 'last_ip', None) or '').strip(),
                         str(getattr(target, 'last_login_ip', None) or '').strip()} - {''}
            if _user_ips:
                shared_ips = list(SharedIP.objects.filter(ip_address__in=_user_ips))
            if last_ip:
                last_ip_shared = SharedIP.objects.filter(ip_address=str(last_ip).strip()).first()
    except Exception:
        shared_ips = []
        last_ip_shared = None
    try:
        from moderation.models import SharedIP as _SharedIP
        shared_ip_kinds = list(_SharedIP.KIND_CHOICES)
    except Exception:
        shared_ip_kinds = []
    active_tab = request.GET.get("tab", "user")
    if active_tab not in USER_ACTION_TABS:
        active_tab = LEGACY_TAB_MAP.get(active_tab, "user")
    return render(request, "user_actions.html", {
        "target": target,
        "active_tab": active_tab,
        "user_action_tabs": USER_ACTION_TABS,
        "admin_change_url": admin_change_url,
        "badges": badges,
        "all_badges": all_badges,
        "tickets": tickets,
        "stripe_sub": stripe_sub,
        "forum_messages": forum_messages,
        "banned_ips": banned_ips,
        "ban_type_options": ban_type_options,
        "active_feature_bans": active_feature_bans,
        "masked_last_ip": masked_last_ip,
        "devices": devices,
        "mod_warnings": mod_warnings,
        "mod_warning_points": mod_warning_points,
        "mod_threshold": mod_threshold,
        "mod_active_warning_count": mod_active_warning_count,
        "mod_events": mod_events,
        "mod_alts": mod_alts,
        "mod_active_bans": mod_active_bans,
        "mod_appeals": mod_appeals,
        "can_ban": can_ban,
        "can_unban": can_unban,
        "can_view_ip": can_view_ip,
        "can_ip_ban": can_ip_ban,
        "can_ip_unban": can_ip_unban,
        "can_review_appeals": can_review_appeals,
        "can_edit_user": can_edit_user,
        "can_export_data": has_permission(request.user, 'user_data_export'),
        "can_email_data": has_permission(request.user, 'user_data_email'),
        "shared_ips": shared_ips,
        "last_ip_shared": last_ip_shared,
        "shared_ip_kinds": shared_ip_kinds,
        "can_manage_shared_ip": can_manage_shared_ip,
    })


@login_required(login_url='/admin/login/')
def shared_ips_view(request):
    """List / flag / unflag shared-mobile IPs exempt from alt detection."""
    if not has_permission(request.user, 'user_view'):
        return redirect('/admin/permission-denied/')
    can_manage = bool(
        has_permission(request.user, 'user_ban') or has_permission(request.user, 'ip_ban'))
    can_view_ip = has_permission(request.user, 'ip_view')
    if request.method == 'POST':
        if not can_manage:
            return redirect('/admin/permission-denied/')
        from moderation import services as _mod
        op = (request.POST.get('op') or '').strip()
        if op == 'flag':
            ip_value = (request.POST.get('ip_address') or '').strip()
            kind = (request.POST.get('kind') or 'mobile').strip() or 'mobile'
            note = (request.POST.get('note') or '').strip()
            if ip_value:
                obj, _ = _mod.mark_shared_ip(ip_value, kind=kind, note=note, actor=request.user)
                if obj:
                    messages.success(request, f"{obj.ip_address} flagged as shared ({obj.get_kind_display()}).")
                else:
                    messages.error(request, "Invalid IP address.")
            else:
                messages.error(request, "Enter an IP address.")
        elif op == 'unflag':
            ip_value = (request.POST.get('ip_address') or '').strip()
            if ip_value and _mod.unmark_shared_ip(ip_value, actor=request.user):
                messages.success(request, f"{ip_value} unflagged.")
            else:
                messages.error(request, "Could not unflag that IP.")
        return redirect('shared-ips')
    try:
        from moderation.models import SharedIP
        rows = list(SharedIP.objects.select_related('created_by').order_by('-created_at')[:500])
    except Exception:
        rows = []
    try:
        from moderation.models import SharedIP as _S
        kinds = list(_S.KIND_CHOICES)
    except Exception:
        kinds = []
    return render(request, 'shared_ips.html', {
        'shared_ips': rows,
        'shared_ip_kinds': kinds,
        'can_manage_shared_ip': can_manage,
        'can_view_ip': can_view_ip,
    })


def ban_user(request, user_id):
    user = CustomUser.objects.get(id=user_id)

    # Prevent banning your own account via this endpoint
    if request.user.id == user.id:
        messages.error(request, "You cannot ban your own account.")
        return redirect('/admin/users-management/')

    if user.banned == True:
        if not has_permission(request.user, 'user_unban'):
            return redirect('/admin/permission-denied/')
        try:
            from moderation import services as _mod
            _mod.unban_user(user, actor=request.user, reason="Toggled via quick ban")
        except Exception:
            user.banned = False
            user.save()
            moderation.invalidate_user_ban_cache(user)
        return redirect("/admin/users-management/")

    if not has_permission(request.user, 'user_ban'):
        return redirect('/admin/permission-denied/')

    try:
        from moderation import services as _mod
        _mod.ban_user(user, reason="", actor=request.user, source="manual")
    except Exception:
        user.banned = True
        user.save()
        moderation.invalidate_user_ban_cache(user)
    return render(request, 'ban.html', {'user': user})


logger = logging.getLogger(__name__)

@login_required(login_url="/admin/login/")
def restart_service(request):
    if not has_permission(request.user, "restart_web"):
        return redirect("/admin/permission-denied/")

    try:
        # Call systemctl via sudo (allowed in /etc/sudoers.d/mybustimes)
        subprocess.run(["/usr/bin/sudo", "/usr/bin/systemctl", "restart", "mybustimes"], check=True)
        messages.success(request, "✅ Service restarted successfully")
    except subprocess.CalledProcessError as e:
        logger.error("Service restart failed: %s", e)
        messages.error(request, "❌ Failed to restart service")
    except FileNotFoundError as e:
        logger.error("systemctl not found: %s", e)
        messages.error(request, "❌ systemctl command not found on server")

    return redirect("/admin/")

def submit_ban_user(request, user_id):
    if not has_permission(request.user, 'user_ban'):
        return redirect('/admin/permission-denied/')

    user = CustomUser.objects.get(id=user_id)
    # Prevent banning your own account
    if request.user.id == user.id:
        messages.error(request, "You cannot ban your own account.")
        return redirect('/admin/users-management/')
    try:
        from moderation import services as _mod
        _mod.ban_user(user, reason=request.POST.get('reason', '') or '',
                      actor=request.user, source="manual")
    except Exception:
        user.banned = True
        user.save()
    return redirect('/admin/users-management/')

def submit_ip_ban_user(request, user_id):
    if not has_permission(request.user, 'ip_ban'):
        return redirect('/admin/permission-denied/')

    user = CustomUser.objects.get(id=user_id)
    # Prevent IP-banning your own account
    if request.user.id == user.id:
        messages.error(request, "You cannot IP-ban your own account.")
        return redirect('/admin/users-management/')
    reason = request.POST.get('reason', 'No reason provided')
    ip = user.last_ip

    # Check if IP is a Docker/local address (172.x.x.x, 10.x.x.x, 192.168.x.x)
    if ip and (ip.startswith('172.') or ip.startswith('10.') or ip.startswith('192.168.')):
        ip = None
        messages.error(request, "IP ban skipped due to local/Docker IP address.")

    try:
        validate_ipv46_address(ip)
    except (ValidationError, TypeError):  # TypeError covers ip=None
        ip = None

    try:
        from moderation import services as _mod
        _mod.ban_user(user, reason=reason, actor=request.user, source="manual")
        if ip:
            banned = _mod.ban_ip_address(ip, reason=reason, related_user=user,
                                         actor=request.user, source="manual")
            if banned is None:
                messages.error(request, "User banned but IP was not bannable (private/reserved).")
        else:
            messages.error(request, "User banned but no valid IP found to ban.")
    except Exception:
        user.banned = True
        user.save()
        if ip:
            BannedIps.objects.create(
                ip_address=ip,
                reason=reason,
                related_user=user
            )
        else:
            messages.error(request, "User banned but no valid IP found to ban.")

    return redirect('/admin/users-management/')

def custom_login(request):
    if request.method == 'POST':
        form = AuthenticationForm(data=request.POST)
        if form.is_valid():
            username = form.cleaned_data.get('username')
            password = form.cleaned_data.get('password')
            user = authenticate(request, username=username, password=password)
            if user is not None:
                login(request, user)
                return redirect('/admin/')  # Redirect to the admin page
    else:
        form = AuthenticationForm()
    return render(request, 'login.html', {'form': form})

def get_user_joins_per_day(period="all"):
    today = timezone.now().date()
    start_date = None

    if period == "this_week":
        start_date = today - timedelta(days=today.weekday())  # Monday
    elif period == "last_week":
        start_date = today - timedelta(days=today.weekday() + 7)
        end_date = start_date + timedelta(days=6)
    elif period == "this_month":
        start_date = today.replace(day=1)
    elif period == "last_month":
        first_day_this_month = today.replace(day=1)
        start_date = (first_day_this_month - timedelta(days=1)).replace(day=1)
        end_date = first_day_this_month - timedelta(days=1)
    elif period == "this_year":
        start_date = today.replace(month=1, day=1)
    elif period == "last_year":
        start_date = today.replace(year=today.year - 1, month=1, day=1)
        end_date = today.replace(year=today.year - 1, month=12, day=31)

    qs = User.objects.annotate(day=TruncDate("date_joined"))

    if start_date:
        if "end_date" in locals():
            qs = qs.filter(date_joined__date__gte=start_date, date_joined__date__lte=end_date)
        else:
            qs = qs.filter(date_joined__date__gte=start_date)

    data = (
        qs.values("day")
        .annotate(count=Count("id"))
        .order_by("day")
    )

    return [{"day": entry["day"].isoformat(), "count": entry["count"]} for entry in data]

@login_required(login_url='/admin/login/')
def dashboard_view(request):
    if not has_permission(request.user, 'admin_dash'):
        return redirect('/admin/permission-denied/')

    # Read filter from query param (?period=this_week)
    period = request.GET.get('period', 'this_week')
    user_joins_per_day = get_user_joins_per_day(period)

    user_count = CustomUser.objects.count()
    now = timezone.now()
    cutoff = now - timedelta(minutes=15)
    active_user_count = User.objects.filter(last_active__gte=cutoff, is_active=True).count()
    signups_today = User.objects.filter(date_joined__date=now.date()).count()

    # Queues needing review, gated by permission so staff only see their own work.
    queues = []
    if has_permission(request.user, 'applications_view'):
        pending_apps = Application.objects.filter(status='pending').order_by('created_at')
        app_count = pending_apps.count()
        queues.append({
            'label': 'pending applications',
            'count': app_count,
            'url': reverse('applications-management'),
            'oldest': pending_apps.first().created_at if app_count else None,
        })
    if has_permission(request.user, 'vehicle_view'):
        vehicle_count = vehicleType.objects.filter(hidden=False, active=False).count()
        queues.append({
            'label': 'pending vehicles',
            'count': vehicle_count,
            'url': reverse('vehicle-approver'),
            'oldest': None,
        })
    if has_permission(request.user, 'livery_view'):
        livery_count = liverie.objects.filter(published=False, declined=False).count()
        queues.append({
            'label': 'pending liveries',
            'count': livery_count,
            'url': reverse('livery-approver'),
            'oldest': None,
        })
    if has_permission(request.user, 'appeal_review'):
        from moderation.models import BanAppeal
        pending_appeals = BanAppeal.objects.filter(status=BanAppeal.STATUS_PENDING).order_by('created_at')
        appeal_count = pending_appeals.count()
        queues.append({
            'label': 'pending ban appeals',
            'count': appeal_count,
            'url': reverse('appeal-reviews'),
            'oldest': pending_appeals.first().created_at if appeal_count else None,
        })

    open_tickets = []
    open_ticket_count = 0
    if has_permission(request.user, 'admin_dash'):
        open_ticket_count = Ticket.objects.filter(status='open').count()
        open_tickets = list(
            Ticket.objects.filter(status='open')
            .select_related('user')
            .order_by('-created_at')[:5]
        )

    from moderation.models import Warning, Ban
    day_ago = now - timedelta(hours=24)
    warning_count = Warning.objects.filter(created_at__gte=day_ago).count()
    recent_warnings = list(
        Warning.objects.filter(created_at__gte=day_ago)
        .select_related('user', 'created_by')
        .order_by('-created_at')[:10]
    )
    ban_count = Ban.objects.filter(created_at__gte=day_ago).count()
    recent_bans = list(
        Ban.objects.filter(created_at__gte=day_ago)
        .select_related('user', 'created_by')
        .order_by('-created_at')[:10]
    )

    return render(request, 'dashboard.html', {
        'user_count': user_count,
        'active_user_count': active_user_count,
        'signups_today': signups_today,
        'user_joins_per_day': json.dumps(user_joins_per_day),
        'current_period': period,
        'queues': queues,
        'queues_total': sum(q['count'] for q in queues),
        'open_tickets': open_tickets,
        'open_ticket_count': open_ticket_count,
        'recent_warnings': recent_warnings,
        'warning_count': warning_count,
        'recent_bans': recent_bans,
        'ban_count': ban_count,
        'can_view_ip': has_permission(request.user, 'ip_view'),
    })
@login_required(login_url='/admin/login/')
def ads_view(request):
    if not has_permission(request.user, 'ad_view'):
        return redirect('/admin/permission-denied/')
    
    feature_toggles = featureToggle.objects.filter(name__in=['mbt_ads', 'google_ads', 'ads'])

    ads = ad.objects.all()
    return render(request, 'ads.html', {'ads': ads, 'feature_toggles': feature_toggles})

@login_required
def admin_site_links(request):
    if not has_permission(request.user, 'admin_dash'):
        return redirect('/admin/permission-denied/')
    
    return render(request, 'admin_site_links.html')


@login_required(login_url='/admin/login/')
def forum_management_view(request):
    if not has_permission(request.user, 'forum_manage'):
        return redirect('/admin/permission-denied/')

    # List forums and threads with discord mappings
    from forum.models import Forum, Thread

    forums = Forum.objects.all().order_by('order', 'name')
    threads = Thread.objects.select_related('forum').order_by('-created_at')[:500]

    return render(request, 'forum_management.html', {
        'forums': forums,
        'threads': threads,
    })


@login_required(login_url='/admin/login/')
def forum_mod_threads(request):
    if not has_permission(request.user, 'forum_manage'):
        return redirect('/admin/permission-denied/')

    from forum.models import Thread

    search = request.GET.get('search', '').strip()
    try:
        page = int(request.GET.get('page', 1))
    except (TypeError, ValueError):
        page = 1

    qs = Thread.objects.select_related('forum').order_by('-created_at')
    if search:
        qs = qs.filter(Q(title__icontains=search) | Q(created_by__icontains=search) | Q(discord_channel_id__icontains=search))

    paginator = Paginator(qs, 50)
    threads = paginator.get_page(page)

    return render(request, 'forum_mod_threads.html', {
        'threads': threads,
        'search': search,
    })


@login_required(login_url='/admin/login/')
def forum_mod_thread_detail(request, thread_id):
    if not has_permission(request.user, 'forum_manage'):
        return redirect('/admin/permission-denied/')

    from forum.models import Thread, Post

    thread = get_object_or_404(Thread, pk=thread_id)

    # search posts by author
    author = request.GET.get('author', '').strip()
    if author:
        posts_qs = thread.posts.filter(author__icontains=author).order_by('created_at')
    else:
        posts_qs = thread.posts.order_by('created_at')

    paginator = Paginator(posts_qs, 200)
    page = request.GET.get('page')
    posts = paginator.get_page(page)

    return render(request, 'forum_mod_thread.html', {
        'thread': thread,
        'posts': posts,
        'author_search': author,
    })


@login_required
@require_POST
def mod_delete_thread(request, thread_id):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)

    from forum.models import Thread
    th = get_object_or_404(Thread, pk=thread_id)
    th.delete()
    messages.success(request, 'Thread deleted')
    return redirect('/admin/forum/moderation/')


@login_required
@require_POST
def mod_recreate_thread(request, thread_id):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)

    from forum.models import Thread, Post
    try:
        th = Thread.objects.get(pk=thread_id)
    except Thread.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Thread not found'}, status=404)
    # Read optional pages parameter to limit how many pages to sync after recreate
    pages = None
    try:
        pages = int(request.POST.get('pages') or request.GET.get('pages') or 0)
        if pages <= 0:
            pages = None
    except Exception:
        pages = None

    # Call the discord bot to create a new thread/channel
    try:
        payload = {
            'title': th.title,
            'content': (_first.content if (_first := th.posts.order_by('created_at').only('content').first()) else '')
        }
        if not settings.DISABLE_JESS:
            resp = requests.post(f"{settings.DISCORD_BOT_API_URL}/create-thread", json=payload, timeout=30)
            resp.raise_for_status()
            new_channel = resp.json().get('thread_id') or resp.json().get('channel_id')
            if new_channel:
                th.discord_channel_id = str(new_channel)
                th.save(update_fields=['discord_channel_id'])
                messages.success(request, 'Recreated thread on Discord')

                # start resync in background for the newly created channel (same behavior as resync)
                t = threading.Thread(target=_resync_thread_background, args=(th.id, 1, pages), daemon=True)
                t.start()
            else:
                messages.error(request, 'Discord API returned no channel id')
        else:
            messages.error(request, 'Discord API is disabled (DISABLE_JESS=True).')
    except Exception as e:
        messages.error(request, f'Failed to recreate thread: {e}')

    return redirect(f'/admin/forum/moderation/thread/{th.id}/')


def _recreate_page_background(task_id, thread_ids, pages_limit=None, sleep_seconds=1):
    from forum.models import Thread
    total = len(thread_ids)
    with RESYNC_LOCK:
        RESYNC_TASKS[task_id] = {'status': 'running', 'total': total, 'processed': 0}

    for tid in thread_ids:
        # check for stop
        with RESYNC_LOCK:
            task = RESYNC_TASKS.get(task_id)
        if not task or task.get('status') == 'stopped':
            break

        try:
            th = Thread.objects.get(pk=tid)
        except Thread.DoesNotExist:
            with RESYNC_LOCK:
                RESYNC_TASKS[task_id]['processed'] += 1
            continue

        try:
            payload = {
                'title': th.title,
                'content': (_first.content if (_first := th.posts.order_by('created_at').only('content').first()) else '')
            }
            if not settings.DISABLE_JESS:
                resp = requests.post(f"{settings.DISCORD_BOT_API_URL}/create-thread", json=payload, timeout=30)
                resp.raise_for_status()
                new_channel = resp.json().get('thread_id') or resp.json().get('channel_id')
                if new_channel:
                    th.discord_channel_id = str(new_channel)
                    th.save(update_fields=['discord_channel_id'])
                    # start per-thread resync for this thread
                    t = threading.Thread(target=_resync_thread_background, args=(th.id, sleep_seconds, pages_limit), daemon=True)
                    t.start()
        except Exception:
            pass

        # mark processed for page-level task
        with RESYNC_LOCK:
            if task_id in RESYNC_TASKS:
                RESYNC_TASKS[task_id]['processed'] += 1

        time.sleep(sleep_seconds)

    # mark done
    with RESYNC_LOCK:
        if task_id in RESYNC_TASKS:
            RESYNC_TASKS[task_id]['status'] = 'done'


@login_required
@require_POST
def mod_recreate_page_api(request):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)

    from forum.models import Thread

    page = int(request.POST.get('page') or request.GET.get('page') or 1)
    search = (request.POST.get('search') or request.GET.get('search') or '').strip()

    qs = Thread.objects.select_related('forum').order_by('-created_at')
    if search:
        qs = qs.filter(Q(title__icontains=search) | Q(created_by__icontains=search) | Q(discord_channel_id__icontains=search))

    paginator = Paginator(qs, 50)
    threads_page = paginator.get_page(page)
    thread_ids = [t.id for t in threads_page.object_list]

    # optional pages param for per-thread resync
    pages_limit = None
    try:
        pages_limit = int(request.POST.get('pages') or request.GET.get('pages') or 0)
        if pages_limit <= 0:
            pages_limit = None
    except Exception:
        pages_limit = None

    # create a unique task id
    task_id = f"page-{int(time.time()*1000)}"

    # start background worker
    t = threading.Thread(target=_recreate_page_background, args=(task_id, thread_ids, pages_limit), daemon=True)
    t.start()

    return JsonResponse({'status': 'started', 'task_id': task_id})


@login_required
def recreate_page_status(request, task_id):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)

    with RESYNC_LOCK:
        task = RESYNC_TASKS.get(task_id)
    if not task:
        return JsonResponse({'status': 'not_found'})
    return JsonResponse({'status': 'ok', 'task': task})


@login_required
@require_POST
def mod_recreate_page(request):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)

    from forum.models import Thread

    # read page and search from the form
    page = int(request.POST.get('page') or request.GET.get('page') or 1)
    search = (request.POST.get('search') or request.GET.get('search') or '').strip()

    qs = Thread.objects.select_related('forum').order_by('-created_at')
    if search:
        qs = qs.filter(Q(title__icontains=search) | Q(created_by__icontains=search) | Q(discord_channel_id__icontains=search))

    paginator = Paginator(qs, 50)
    threads_page = paginator.get_page(page)

    # optional pages param to pass to the resync worker for each recreated thread
    pages_limit = None
    try:
        pages_limit = int(request.POST.get('pages') or request.GET.get('pages') or 0)
        if pages_limit <= 0:
            pages_limit = None
    except Exception:
        pages_limit = None

    created = 0
    for th in threads_page.object_list:
        try:
            payload = {
                'title': th.title,
                'content': (_first.content if (_first := th.posts.order_by('created_at').only('content').first()) else '')
            }
            if not settings.DISABLE_JESS:
                resp = requests.post(f"{settings.DISCORD_BOT_API_URL}/create-thread", json=payload, timeout=30)
                resp.raise_for_status()
                new_channel = resp.json().get('thread_id') or resp.json().get('channel_id')
                if new_channel:
                    th.discord_channel_id = str(new_channel)
                    th.save(update_fields=['discord_channel_id'])
                    # start resync in background for the newly created channel
                    t = threading.Thread(target=_resync_thread_background, args=(th.id, 1, pages_limit), daemon=True)
                    t.start()
                    created += 1
        except Exception:
            # ignore per-thread failures and continue
            continue

    messages.success(request, f'Recreated {created} threads on this page (attempted {len(threads_page.object_list)}).')
    return redirect(f'/admin/forum/moderation/?page={page}&search={search}')


@login_required
@require_POST
def mod_delete_post(request, post_id):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)

    from forum.models import Post
    post = get_object_or_404(Post, pk=post_id)
    thread_id = post.thread_id
    post.delete()
    messages.success(request, 'Post deleted')
    return redirect(f'/admin/forum/moderation/thread/{thread_id}/')


def _resync_thread_background(thread_id, sleep_seconds=1, pages=None):
    from forum.models import Thread, Post
    from django.conf import settings
    try:
        th = Thread.objects.get(pk=thread_id)
    except Thread.DoesNotExist:
        return
    if not th.discord_channel_id:
        with RESYNC_LOCK:
            RESYNC_TASKS.pop(thread_id, None)
        return

    # Determine posts to process. If pages specified, take newest `pages` pages worth
    if pages:
        try:
            pages = int(pages)
        except Exception:
            pages = None

    if pages and pages > 0:
        # get newest posts first, up to pages * POSTS_PER_PAGE
        subset = list(th.posts.order_by('-created_at').all()[: pages * POSTS_PER_PAGE])
        # we want to send in chronological order within that subset
        posts = list(reversed(subset))
    else:
        posts = list(th.posts.order_by('created_at').all())

    total = len(posts)
    with RESYNC_LOCK:
        RESYNC_TASKS[thread_id] = {
            'status': 'running',
            'total': total,
            'processed': 0,
        }
    for post in posts:
        # check for control signals
        with RESYNC_LOCK:
            task = RESYNC_TASKS.get(thread_id)
        if not task:
            # stopped externally
            break

        # pause handling
        while True:
            with RESYNC_LOCK:
                task = RESYNC_TASKS.get(thread_id)
                if not task:
                    break
                status = task.get('status')
            if not task or status == 'stopped':
                break
            if status == 'paused':
                time.sleep(1)
                continue
            break

        with RESYNC_LOCK:
            task = RESYNC_TASKS.get(thread_id)
            if not task or task.get('status') == 'stopped':
                break

        data = {
            'channel_id': str(th.discord_channel_id),
            'send_by': post.author,
            'message': post.content,
        }

        files = None
        if getattr(post, 'image', None):
            try:
                img_path = post.image.path
                if os.path.exists(img_path):
                    with open(img_path, 'rb') as f:
                        files = {'image': (os.path.basename(img_path), f.read())}
            except Exception:
                files = None

        # Send via Discord bot API
        try:
            if not settings.DISABLE_JESS:
                requests.post(f"{settings.DISCORD_BOT_API_URL}/send-message", data=data, files=files, timeout=30)
        except Exception:
            pass

        # avoid rate limits and be gentle
        time.sleep(sleep_seconds)

        # mark processed
        with RESYNC_LOCK:
            if thread_id in RESYNC_TASKS:
                RESYNC_TASKS[thread_id]['processed'] += 1


@login_required
@require_POST
def resync_thread(request, thread_id):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)
    # Read optional pages parameter from POST (AJAX) to limit how many pages to sync
    pages = None
    try:
        pages = int(request.POST.get('pages') or request.GET.get('pages') or 0)
        if pages <= 0:
            pages = None
    except Exception:
        pages = None

    # Start background thread to slowly resend posts
    t = threading.Thread(target=_resync_thread_background, args=(thread_id, 1, pages), daemon=True)
    t.start()

    messages.success(request, 'Resync started in background. This may take some time.')
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'status': 'started', 'thread_id': thread_id})

    return redirect('/admin/forum-management/')


@login_required
def resync_status(request, thread_id):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)

    with RESYNC_LOCK:
        task = RESYNC_TASKS.get(thread_id)
    if not task:
        return JsonResponse({'status': 'not_found'})

    return JsonResponse({'status': 'ok', 'task': task})


@login_required
@require_POST
def resync_pause(request, thread_id):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)
    with RESYNC_LOCK:
        task = RESYNC_TASKS.get(thread_id)
        if task:
            task['status'] = 'paused'
            return JsonResponse({'status': 'paused'})
    return JsonResponse({'status': 'not_found'})


@login_required
@require_POST
def resync_resume(request, thread_id):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)
    with RESYNC_LOCK:
        task = RESYNC_TASKS.get(thread_id)
        if task:
            task['status'] = 'running'
            return JsonResponse({'status': 'running'})
    return JsonResponse({'status': 'not_found'})


@login_required
@require_POST
def resync_stop(request, thread_id):
    if not has_permission(request.user, 'forum_manage'):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)
    with RESYNC_LOCK:
        if thread_id in RESYNC_TASKS:
            RESYNC_TASKS[thread_id]['status'] = 'stopped'
            # remove task entry after marking stopped
            RESYNC_TASKS.pop(thread_id, None)
            return JsonResponse({'status': 'stopped'})
    return JsonResponse({'status': 'not_found'})


@login_required(login_url='/admin/login/')
def edit_ad(request, ad_id):
    if not has_permission(request.user, 'ad_edit'):
        return redirect('/admin/permission-denied/')
    
    ads = ad.objects.get(id=ad_id)

    if request.method == 'POST':
        form = AdForm(request.POST, request.FILES, instance=ads)
        if form.is_valid():
            form.save()
            return redirect('/admin/ads-management/')  # or any success page
    else:
        form = AdForm(instance=ads)

    return render(request, 'edit_ad.html', {'form': form})

@login_required(login_url='/admin/login/')
def delete_ad(request, ad_id):
    if not has_permission(request.user, 'ad_delete'):
        return redirect('/admin/permission-denied/')
    
    ads = ad.objects.get(id=ad_id)
    ads.delete()
    return redirect('/admin/ads-management/')

@login_required(login_url='/admin/login/')
def add_ad(request):
    if not has_permission(request.user, 'ad_add'):
        return redirect('/admin/permission-denied/')
    
    if request.method == 'POST':
        form = AdForm(request.POST, request.FILES)
        if form.is_valid():
            form.save()
            return redirect('/admin/ads-management/')
    else:
        form = AdForm()

    return render(request, 'add_ad.html', {'form': form})


@login_required(login_url='/admin/login/')
def users_view(request):
    if not has_permission(request.user, 'user_view'):
        return redirect('/admin/permission-denied/')

    search_query = request.GET.get('search', '')
    standing = request.GET.get('standing', 'all')
    sort_by = request.GET.get('sort', 'join_date')  # default sort
    order = request.GET.get('order', 'desc')  # 'asc' or 'desc'

    users_list = CustomUser.objects.all()

    if search_query:
        if has_permission(request.user, 'ip_view'):
            users_list = users_list.filter(
                Q(username__icontains=search_query) |
                Q(email__icontains=search_query) |
                Q(last_ip__icontains=search_query)
            )
        else:
            users_list = users_list.filter(
                Q(username__icontains=search_query) |
                Q(email__icontains=search_query)
            )

    if standing == 'banned':
        users_list = users_list.filter(banned=True)
    elif standing == 'inactive':
        users_list = users_list.filter(is_active=False)
    elif standing == 'staff':
        users_list = users_list.filter(is_staff=True)
    elif standing == 'flagged':
        from moderation.models import Warning
        flagged_ids = (
            Warning.objects.filter(cleared=False)
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
            .values_list('user_id', flat=True)
        )
        users_list = users_list.filter(id__in=flagged_ids)

    if sort_by in ['username', 'email', 'join_date', 'last_active']:
        if order == 'desc':
            sort_by = '-' + sort_by
        users_list = users_list.order_by(sort_by)

    paginator = Paginator(users_list, 100)
    page_number = request.GET.get("page")
    users = paginator.get_page(page_number)

    # Attach active warning points for this page in a single query.
    from django.db.models import Sum
    from moderation.models import Warning
    page_ids = [u.id for u in users]
    points_by_user = dict(
        Warning.objects.filter(user_id__in=page_ids, cleared=False)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .values('user_id')
        .annotate(pts=Sum('points'))
        .values_list('user_id', 'pts')
    )
    for u in users:
        u.warning_points = points_by_user.get(u.id, 0)

    sortable_fields = ['username', 'join_date', 'last_active']

    context = {
        'users': users,
        'search_query': search_query,
        'standing': standing,
        'current_sort': sort_by.lstrip('-'),
        'current_order': order,
        'sortable_fields': sortable_fields,
        'can_view_ip': has_permission(request.user, 'ip_view'),
    }

    return render(request, 'users.html', context)

@login_required(login_url='/admin/login/')
def edit_user(request, user_id):
    if not has_permission(request.user, 'user_edit'):
        return redirect('/admin/permission-denied/')
    
    badges = badge.objects.all()
    user = CustomUser.objects.get(id=user_id)
    active_ban_type_ids = set(user.banned_from.values_list('id', flat=True))
    ban_type_options = [
        {
            'id': ban_type.id,
            'name': ban_type.name,
            'label': str(ban_type),
            'active': ban_type.id in active_ban_type_ids,
        }
        for ban_type in BanType.objects.all().order_by('name')
    ]
    return render(request, 'edit_user.html', {
        'user': user,
        'badges': badges,
        'ban_type_options': ban_type_options,
    })

@login_required(login_url='/admin/login/')
def update_user(request, user_id):
    if not has_permission(request.user, 'user_edit'):
        return redirect('/admin/permission-denied/')
    
    user = CustomUser.objects.get(id=user_id)

    if (request.POST.get('banned') == 'on'):
        user.badges.set([48])
    else:
        user.badges.set(request.POST.getlist('badges'))

    if request.method == "POST":
        user.username = request.POST.get('username')
        user.email = request.POST.get('email')
        user.banned = request.POST.get('banned') == 'on'
        
        user.save()
        user.banned_from.set(BanType.objects.filter(id__in=request.POST.getlist('banned_from')))
    return redirect('/admin/users-management/')

@login_required(login_url='/admin/login/')
def delete_user(request, user_id):
    if not has_permission(request.user, 'user_delete'):
        return redirect('/admin/permission-denied/')
    
    user = CustomUser.objects.get(id=user_id)
    user.delete()

@login_required(login_url='/admin/login/')
def feature_toggles_view(request):
    if not has_permission(request.user, 'feature_toggle_view'):
        return redirect('/admin/permission-denied/')
    
    feature_toggles = featureToggle.objects.all()
    return render(request, 'feature_toggles.html', {'feature_toggles': feature_toggles})

@login_required(login_url='/admin/login/')
def enable_feature(request, feature_id):
    if not has_permission(request.user, 'feature_toggle_enable'):
        return redirect('/admin/permission-denied/')

    feature = featureToggle.objects.get(id=feature_id)
    feature.enabled = True
    feature.coming_soon = False
    feature.maintenance = False
    feature.save()
    clear_feature_toggle_cache(feature.name)
    return redirect('/admin/feature-toggles-management/')

@login_required(login_url='/admin/login/')
def maintenance_feature(request, feature_id):
    if not has_permission(request.user, 'feature_toggle_maintenance'):
        return redirect('/admin/permission-denied/')
    
    feature = featureToggle.objects.get(id=feature_id)
    feature.maintenance = True
    feature.coming_soon = False
    feature.enabled = False
    feature.save()
    clear_feature_toggle_cache(feature.name)
    return redirect('/admin/feature-toggles-management/')

@login_required(login_url='/admin/login/')
def disable_feature(request, feature_id):
    if not has_permission(request.user, 'feature_toggle_disable'):
        return redirect('/admin/permission-denied/')
    
    feature = featureToggle.objects.get(id=feature_id)
    feature.enabled = False
    feature.coming_soon = False
    feature.maintenance = False
    feature.save()
    clear_feature_toggle_cache(feature.name)
    return redirect('/admin/feature-toggles-management/')

@login_required(login_url='/admin/login/')
def enable_ad_feature(request, feature_id):
    if not has_permission(request.user, 'feature_toggle_enable'):
        return redirect('/admin/permission-denied/')

    feature = featureToggle.objects.get(id=feature_id)
    feature.enabled = True
    feature.coming_soon = False
    feature.maintenance = False
    feature.save()
    clear_feature_toggle_cache(feature.name)
    return redirect('/admin/ads-management/')

@login_required(login_url='/admin/login/')
def disable_ad_feature(request, feature_id):
    if not has_permission(request.user, 'feature_toggle_disable'):
        return redirect('/admin/permission-denied/')
    
    feature = featureToggle.objects.get(id=feature_id)
    feature.enabled = False
    feature.coming_soon = False
    feature.maintenance = False
    feature.save()
    clear_feature_toggle_cache(feature.name)
    return redirect('/admin/ads-management/')

from django.core.paginator import Paginator, PageNotAnInteger, EmptyPage
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect


@login_required(login_url='/admin/login/')
def livery_management(request):
    if not has_permission(request.user, 'livery_view'):
        return redirect('/admin/permission-denied/')


    search_query = request.GET.get('q', '')
    liveries_list = liverie.objects.filter(name__icontains=search_query, declined=False).order_by('name')

    paginator = Paginator(liveries_list, 100)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # If AJAX, return partial HTML
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        html = render_to_string('partials/livery_table.html', {'page_obj': page_obj})
        return JsonResponse({'html': html})

    return render(request, 'livery.html', {'page_obj': page_obj, 'search_query': search_query, 'approver': False})

@login_required(login_url='/admin/login/')
def vehicle_management(request):
    if not has_permission(request.user, 'vehicle_view'):
        return redirect('/admin/permission-denied/')


    search_query = request.GET.get('q', '')
    vehicles_list = vehicleType.objects.filter(type_name__icontains=search_query, hidden=False).order_by('type_name')

    paginator = Paginator(vehicles_list, 100)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # If AJAX, return partial HTML
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        html = render_to_string('partials/vehicle_table.html', {'page_obj': page_obj})
        return JsonResponse({'html': html})

    return render(request, 'vehicles-manage.html', {'page_obj': page_obj, 'search_query': search_query, 'approver': False})

@login_required(login_url='/admin/login/')
def vehicle_approver(request):
    if not has_permission(request.user, 'vehicle_view'):
        return redirect('/admin/permission-denied/')


    search_query = request.GET.get('q', '')
    vehicles_list = vehicleType.objects.filter(type_name__icontains=search_query, hidden=False, active=False).order_by('type_name')

    paginator = Paginator(vehicles_list, 100)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # If AJAX, return partial HTML
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        html = render_to_string('partials/vehicle_table.html', {'page_obj': page_obj})
        return JsonResponse({'html': html})

    return render(request, 'vehicles-manage.html', {'page_obj': page_obj, 'search_query': search_query, 'approver': True})


@login_required(login_url='/admin/login/')
def livery_approver(request):
    if not has_permission(request.user, 'livery_view'):
        return redirect('/admin/permission-denied/')


    search_query = request.GET.get('q', '')
    liveries_list = liverie.objects.filter(name__icontains=search_query, published=False, declined=False).order_by('name')

    paginator = Paginator(liveries_list, 100)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # If AJAX, return partial HTML
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        html = render_to_string('partials/livery_table.html', {'page_obj': page_obj})
        return JsonResponse({'html': html})

    return render(request, 'livery.html', {'page_obj': page_obj, 'search_query': search_query, 'approver': True})


@login_required(login_url='/admin/login/')
def publish_livery(request, livery_id):
    force = request.GET.get('force', 'false').lower() == 'true'

    if not has_permission(request.user, 'livery_publish'):
        return redirect('/admin/permission-denied/')
    
    page_number = request.GET.get('page')
    livery = liverie.objects.get(id=livery_id)
    checkDuplicate = liverie.objects.filter(name__iexact=livery.name).exclude(id=livery_id).exclude(declined=True).exists()
    if not checkDuplicate or force == True:
        livery.published = True
        livery.declined = False
        livery.aproved_by = request.user
        livery.save()
        return redirect('/admin/livery-management/pending/?page=' + str(page_number))

    other_liveries = liverie.objects.filter(name__iexact=livery.name).exclude(id=livery_id)
    return render(request, 'dupe_livery_check.html', {'livery': livery, 'other_liveries': other_liveries})

@login_required(login_url='/admin/login/')
def publish_vehicle(request, vehicle_id):
    if not has_permission(request.user, 'vehicle_publish'):
        return redirect('/admin/permission-denied/')

    page_number = request.GET.get('page')

    vehicle = vehicleType.objects.get(id=vehicle_id)
    vehicle.active = True
    vehicle.save()

    return redirect('/admin/vehicle-management/pending/?page=' + str(page_number))

@login_required(login_url='/admin/login/')
def edit_livery(request, livery_id):
    if not has_permission(request.user, 'livery_edit'):
        return redirect('/admin/permission-denied/')
    
    page_number = request.GET.get('page')

    if request.method == 'POST':
        livery = liverie.objects.get(id=livery_id)
        form = LiveryForm(request.POST, instance=livery, request_user=request.user)
        if form.is_valid():
            form.save()
            return redirect('/admin/livery-management/?page=' + str(page_number))
    else:
        livery = liverie.objects.get(id=livery_id)
        form = LiveryForm(instance=livery, request_user=request.user)
    
    return render(request, 'edit_livery.html', {'form': form})

@login_required(login_url='/admin/login/')
def edit_vehicle(request, vehicle_id):
    if not has_permission(request.user, 'vehicle_edit'):
        return redirect('/admin/permission-denied/')
    
    page_number = request.GET.get('page')

    if request.method == 'POST':
        vehicle = vehicleType.objects.get(id=vehicle_id)
        form = VehicleForm(request.POST, instance=vehicle)
        if form.is_valid():
            form.save()
            return redirect('/admin/vehicle-management/?page=' + str(page_number))
    else:
        vehicle = vehicleType.objects.get(id=vehicle_id)
        form = VehicleForm(instance=vehicle)

    return render(request, 'edit_vehicle.html', {'form': form})

@login_required(login_url='/admin/login/')
def delete_livery(request, livery_id):
    if not has_permission(request.user, 'livery_delete'):
        return redirect('/admin/permission-denied/')
    
    # Use get_object_or_404 for better error handling
    livery = get_object_or_404(liverie, id=livery_id)

    page_number = request.GET.get('page', '1')

    # Check if any vehicle is using this livery
    if fleet.objects.filter(livery=livery).exists():
        other_liveries = liverie.objects.filter(name=livery.name).exclude(id=livery_id)
        return render(request, 'dupe_livery.html', {'livery': livery, 'other_liveries': other_liveries})

    livery.declined = True
    livery.published = False
    livery.save()
    return redirect(f'/admin/livery-management/pending/?page={page_number}')

@login_required(login_url='/admin/login/')
def delete_vehicle(request, vehicle_id):
    if not has_permission(request.user, 'vehicle_delete'):
        return redirect('/admin/permission-denied/')

    vehicle = vehicleType.objects.get(id=vehicle_id)
    page_number = request.GET.get('page')

    # Check if any vehicle in MyBusTimes.fleet is using this vehicle
    if fleet.objects.filter(vehicleType=vehicle).exists():
        other_vehicles = vehicleType.objects.filter(type_name=vehicle.type_name).exclude(id=vehicle_id)

        return render(request, 'dupe_vehicle.html', {'vehicle': vehicle, 'other_vehicles': other_vehicles})

    vehicle.delete()
    return redirect('/admin/vehicle-management/?page=' + str(page_number))

@login_required(login_url='/admin/login/')
def replace_livery(request):
    if not has_permission(request.user, 'livery_replace'):
        return redirect('/admin/permission-denied/')
    
    old_livery = liverie.objects.get(id=request.GET.get('old'))
    new_livery = liverie.objects.get(id=request.GET.get('new'))

    fleet.objects.filter(livery=old_livery).update(livery=new_livery)

    page_number = request.GET.get('page')

    old_livery.declined = True
    old_livery.save()
    return redirect('/admin/livery-management/?page=' + str(page_number))

@login_required(login_url='/admin/login/')
def replace_vehicle(request):
    if not has_permission(request.user, 'vehicle_replace'):
        return redirect('/admin/permission-denied/')

    old_vehicle = vehicleType.objects.get(id=request.GET.get('old'))
    new_vehicle = vehicleType.objects.get(id=request.GET.get('new'))

    fleet.objects.filter(vehicleType=old_vehicle).update(vehicleType=new_vehicle)

    page_number = request.GET.get('page')

    old_vehicle.delete()
    return redirect('/admin/vehicle-management/?page=' + str(page_number))

@login_required(login_url='/admin/login/')
def applications_management(request):
    if not has_permission(request.user, 'applications_view'):
        return redirect('/admin/permission-denied/')

    page_number = request.GET.get('page', 1)
    applications_qs = Application.objects.all().order_by('-created_at')

    paginator = Paginator(applications_qs, 10)  # Show 10 applications per page
    try:
        applications = paginator.page(page_number)
    except PageNotAnInteger:
        applications = paginator.page(1)
    except EmptyPage:
        applications = paginator.page(paginator.num_pages)

    return render(request, 'applications_management.html', {
        'applications': applications
    })

@login_required(login_url='/admin/login/')
def application_detail(request, application_id):
    if not has_permission(request.user, 'applications_view'):
        return redirect('/admin/permission-denied/')

    application = get_object_or_404(Application, pk=application_id)

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "continue":
            # Create a new group chat
            chat = Chat.objects.create(
                chat_type="group_private",
                name=f"Group chat for application #{application.id}",
                description=f"Group chat for application #{application.id}",
                created_by=request.user
            )

            # Add applicant
            ChatMember.objects.create(chat=chat, user=application.applicant, is_admin=False)

            # Add all users with mbt_admin permission
            admins = CustomUser.objects.filter(username=request.user.username).distinct()
            for admin_user in admins:
                ChatMember.objects.create(chat=chat, user=admin_user, is_admin=True)



            # Link the chat to the application
            application.chat = chat
            application.status = "accepted"
            application.save()

            # Send email to applicant
            chat_link = f"https://mybustimes.cc/chat/{chat.id}/"
            subject = "Your Application Has Been Accepted"
            message = (
                f"Hello {application.applicant.get_full_name() or application.applicant.username},\n\n"
                f"Your application has been accepted. We've created a group chat so we can continue the process.\n"
                f"You can join the chat here: {chat_link}\n\n"
                "Thank you,\nThe MyBusTimes Team"
            )

            send_mail(
                subject,
                message,
                settings.DEFAULT_FROM_EMAIL,
                [application.applicant.email],
                fail_silently=False,
            )

            return redirect("chat_detail", chat_id=chat.id)

        elif action == "decline":
            application.status = "declined"
            application.save()
            return redirect("applications_management")

    return render(request, "application_detail.html", {
        "application": application,
        "answers": application.question_answers or {}
    })


# ---------------------------------------------------------------------------
# Roles (MBTTeam) management
# ---------------------------------------------------------------------------

def _require_role_manage(request):
    if not request.user.is_authenticated:
        return redirect('/admin/login/')
    if not has_permission(request.user, 'role_manage'):
        return redirect('/admin/permission-denied/')
    return None


@login_required(login_url='/admin/login/')
def roles_view(request):
    denied = _require_role_manage(request)
    if denied:
        return denied
    from main.models import MBTTeam
    from .permissions import ensure_staff_permissions, grouped_permissions

    ensure_staff_permissions()
    teams = list(
        MBTTeam.objects.all().prefetch_related('permissions', 'team_members').order_by('name')
    )
    return render(request, 'roles.html', {
        'teams': teams,
        'grouped': grouped_permissions(),
    })


@login_required(login_url='/admin/login/')
def role_detail_view(request, team_id):
    denied = _require_role_manage(request)
    if denied:
        return denied
    from main.models import MBTTeam, MBTAdminPermission
    from .permissions import ensure_staff_permissions, grouped_permissions, get_user_perm_names

    ensure_staff_permissions()
    team = get_object_or_404(MBTTeam.objects.prefetch_related('permissions'), pk=team_id)
    team_perm_names = set(team.permissions.values_list('name', flat=True))

    if request.method == 'POST':
        action = request.POST.get('action', 'save_perms')

        if action == 'save_perms':
            wanted = set(request.POST.getlist('permissions'))
            # Non-superusers can only grant perms they themselves hold
            # (prevents privilege escalation).
            if not request.user.is_superuser:
                own = get_user_perm_names(request.user)
                illegal = wanted - own
                if illegal:
                    messages.error(
                        request,
                        f"You can't grant permissions you don't have: {', '.join(sorted(illegal))}.",
                    )
                    return redirect('role-detail', team_id=team.id)
            # Prevent removing role_manage from your own role (lockout guard).
            if (not request.user.is_superuser and 'role_manage' in team_perm_names
                    and 'role_manage' not in wanted
                    and getattr(request.user, 'mbt_team_id', None) == team.id):
                messages.error(request, "You can't remove role management from your own role.")
                return redirect('role-detail', team_id=team.id)
            new_name = (request.POST.get('name') or '').strip()
            if new_name and new_name != team.name:
                if MBTTeam.objects.filter(name=new_name).exclude(pk=team.pk).exists():
                    messages.error(request, f"A role named '{new_name}' already exists.")
                    return redirect('role-detail', team_id=team.id)
                team.name = new_name
                team.save(update_fields=['name'])
            valid = MBTAdminPermission.objects.filter(name__in=wanted)
            team.permissions.set(valid)
            messages.success(request, f"Role '{team.name}' updated ({valid.count()} permission(s)).")
            return redirect('role-detail', team_id=team.id)

        if action == 'add_member':
            username = (request.POST.get('username') or '').strip()
            if not username:
                messages.error(request, "Enter a username to add.")
                return redirect('role-detail', team_id=team.id)
            try:
                member = CustomUser.objects.get(username=username)
            except CustomUser.DoesNotExist:
                messages.error(request, f"No user found with username '{username}'.")
                return redirect('role-detail', team_id=team.id)
            if not request.user.is_superuser:
                own = get_user_perm_names(request.user)
                if not set(team_perm_names) <= own:
                    messages.error(request, "You can't assign members to a role with permissions you don't have.")
                    return redirect('role-detail', team_id=team.id)
            member.mbt_team = team
            member.save(update_fields=['mbt_team'])
            messages.success(request, f"{member.username} added to '{team.name}'.")
            return redirect('role-detail', team_id=team.id)

        if action == 'remove_member':
            member_id = request.POST.get('user_id')
            try:
                member = CustomUser.objects.get(pk=member_id, mbt_team=team)
            except (CustomUser.DoesNotExist, TypeError, ValueError):
                messages.error(request, "Member not found in this role.")
                return redirect('role-detail', team_id=team.id)
            if member.pk == request.user.pk:
                messages.error(request, "You can't remove yourself from your own role. Ask another admin.")
                return redirect('role-detail', team_id=team.id)
            member.mbt_team = None
            member.save(update_fields=['mbt_team'])
            messages.success(request, f"{member.username} removed from '{team.name}'.")
            return redirect('role-detail', team_id=team.id)

    members = list(CustomUser.objects.filter(mbt_team=team).order_by('username')[:500])
    member_count_total = CustomUser.objects.filter(mbt_team=team).count()
    search_username = request.GET.get('member_search', '').strip()
    search_results = []
    if search_username:
        search_results = list(
            CustomUser.objects.filter(username__icontains=search_username).order_by('username')[:10]
        )
    return render(request, 'role_detail.html', {
        'team': team,
        'team_perm_names': team_perm_names,
        'grouped': grouped_permissions(),
        'members': members,
        'member_count_total': member_count_total,
        'search_username': search_username,
        'search_results': search_results,
    })


@login_required(login_url='/admin/login/')
def role_create_view(request):
    denied = _require_role_manage(request)
    if denied:
        return denied
    from main.models import MBTTeam, MBTAdminPermission
    from .permissions import ensure_staff_permissions, grouped_permissions, get_user_perm_names

    ensure_staff_permissions()
    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        wanted = set(request.POST.getlist('permissions'))
        if not name:
            messages.error(request, "Role needs a name (e.g. Mod, Mod Manager, Leadership).")
            return redirect('roles')
        if MBTTeam.objects.filter(name=name).exists():
            messages.error(request, f"A role named '{name}' already exists.")
            return redirect('roles')
        if not request.user.is_superuser:
            own = get_user_perm_names(request.user)
            illegal = wanted - own
            if illegal:
                messages.error(request, f"You can't grant permissions you don't have: {', '.join(sorted(illegal))}.")
                return redirect('roles')
        team = MBTTeam.objects.create(name=name)
        team.permissions.set(MBTAdminPermission.objects.filter(name__in=wanted))
        messages.success(request, f"Role '{name}' created.")
        return redirect('role-detail', team_id=team.id)
    return render(request, 'role_form.html', {
        'grouped': grouped_permissions(),
        'selected': set(),
    })


@login_required(login_url='/admin/login/')
def role_delete_view(request, team_id):
    denied = _require_role_manage(request)
    if denied:
        return denied
    from main.models import MBTTeam

    team = get_object_or_404(MBTTeam, pk=team_id)
    if request.method != 'POST':
        return redirect('role-detail', team_id=team.id)
    if getattr(request.user, 'mbt_team_id', None) == team.id:
        messages.error(request, "You can't delete your own role.")
        return redirect('role-detail', team_id=team.id)
    member_count = CustomUser.objects.filter(mbt_team=team).count()
    if member_count:
        messages.error(
            request,
            f"Move or remove the {member_count} member(s) from '{team.name}' before deleting it.",
        )
        return redirect('role-detail', team_id=team.id)
    name = team.name
    team.delete()
    messages.success(request, f"Role '{name}' deleted.")
    return redirect('roles')

@login_required(login_url='/admin/login/')
def flip_livery(request):    
    return render(request, 'flip.html')

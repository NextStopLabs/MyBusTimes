from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from django import forms
from django.shortcuts import render, get_object_or_404
from django.utils import timezone
from django.http import JsonResponse
from .models import Ticket, TicketMessage, TicketType, Notification
from django.db.models import Q
from django.views.decorators.csrf import csrf_exempt
from django.urls import reverse
from main.models import UserKeys, CustomUser
from main.username_utils import profile_path_for
from django_ratelimit.decorators import ratelimit
from django.utils.html import strip_tags
from django.conf import settings
from mybustimes.http_client import post as http_post
from requests import RequestException
import json
import logging

logger = logging.getLogger(__name__)

def ticket_banned(request):
    return render(request, 'ticket_banned.html')

class TicketForm(forms.ModelForm):
    message = forms.CharField(
        widget=forms.Textarea(attrs={'rows': 4, 'placeholder': 'Describe your issue...'}),
        required=True,
        label="Message"
    )

    class Meta:
        model = Ticket
        fields = ['ticket_type']  # Remove 'priority'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['ticket_type'].queryset = TicketType.objects.filter(active=True)

class TicketMessageForm(forms.ModelForm):
    class Meta:
        model = TicketMessage
        fields = ['content', 'files']
        widgets = {
            'content': forms.Textarea(attrs={'rows': 3, 'placeholder': 'Type your message...'})
        }

@login_required
def rebuild_ticket_channel(request, ticket_id):
    if not request.user.is_superuser:
        return JsonResponse({"error": "Not allowed"}, status=403)

    ticket = get_object_or_404(
        Ticket.objects.select_related('ticket_type', 'user', 'assigned_team'),
        id=ticket_id
    )

    # ---- 1. Delete old channel (optional but recommended) ----
    if ticket.discord_channel_id:
        try:
            if not settings.DISABLE_JESS:
                http_post(settings.DISCORD_BOT_API_URL + "/delete-channel", data={
                    "channel_id": ticket.discord_channel_id
                }, timeout=5)
        except RequestException:
            logger.exception("Failed to delete old ticket Discord channel")

    # ---- 2. Create new channel ----
    create_payload = {
        "channel_name": f"mbt-ticket-{ticket.id}",
        "category_id": ticket.ticket_type.discord_category_id,
    }

    if settings.DISABLE_JESS:
        return JsonResponse({"error": "Discord bot API is disabled (DISABLE_JESS=True)."}, status=503)

    resp = None
    try:
        resp = http_post(settings.DISCORD_BOT_API_URL + "/create-channel", data=create_payload, timeout=10)
    except RequestException:
        logger.exception("Failed to create ticket Discord channel")

    if resp is not None:
        try:
            json_resp = resp.json()
            new_channel_id = json_resp.get("channel_id")
        except ValueError:
            return JsonResponse({"error": "Bot returned invalid JSON", "raw": resp.text}, status=500)
    else:
        return JsonResponse({"error": "Failed to contact Discord bot API"}, status=502)

    if not new_channel_id:
        return JsonResponse({"error": "Bot did not return a channel ID"}, status=500)

    ticket.discord_channel_id = new_channel_id
    ticket.save()

    # ---- 3. Rebuild full ticket message history ----
    header = (
        f"🛠 **TICKET CHANNEL REBUILT**\n"
        f"Ticket ID: {ticket.id}\n"
        f"Status: {ticket.get_status_display()}\n"
        f"Priority: {ticket.get_priority_display()}\n"
        f"Type: {ticket.ticket_type.type_name}\n"
        f"Opened By: {ticket.user.username if ticket.user else ticket.sender_email}\n"
        f"Assigned Team: {ticket.assigned_team.name if ticket.assigned_team else 'None'}\n"
        f"---\n"
    )

    # Send header first
    if not settings.DISABLE_JESS:
        try:
            http_post(settings.DISCORD_BOT_API_URL + "/send-message", data={
                "channel_id": new_channel_id,
                "send_by": "SYSTEM",
                "message": header,
            })
        except RequestException:
            logger.exception("Failed to send rebuilt header for ticket %s", ticket.id)

    # ---- 4. Send each message individually (better formatting, supports files) ----
    messages = (
        ticket.messages
        .select_related('sender')
        .only('id', 'username', 'content', 'files', 'created_at', 'sender__username')
        .order_by("created_at")
    )

    for msg in messages:
        sender = msg.username if msg.username else msg.sender
        text = strip_tags(msg.content)

        file_payload = None

        if msg.files:
            try:
                with open(msg.files.path, "rb") as f:
                    file_payload = {
                        "file": (msg.files.name, f.read())
                    }
            except (OSError, ValueError):
                logger.warning("Missing file for TicketMessage %s, skipping attachment", msg.id)
                file_payload = None

            text += f"\n\n{msg.files.url}?raw=1"

        try:
            if not settings.DISABLE_JESS:
                http_post(
                    settings.DISCORD_BOT_API_URL + "/send-message",
                    data={
                        "channel_id": new_channel_id,
                        "send_by": sender,
                        "message": text,
                    },
                    files=file_payload
                )
        except Exception:
            logger.exception("Failed to resend message %s", msg.id)

    return redirect("ticket_detail", ticket_id=ticket.id)

@csrf_exempt
def ticket_list_api(request):
    if request.user.is_authenticated and request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    if request.method == "GET":
        discord_channel_id = request.GET.get("discord_channel_id")

        if discord_channel_id:
            ticket = Ticket.objects.filter(discord_channel_id=discord_channel_id).first()
            if ticket:
                if ticket.sender_email:
                    is_email_ticket = True
                else:
                    is_email_ticket = False

                data = {
                    "id": ticket.id,
                    "status": ticket.get_status_display(),
                    "priority": ticket.get_priority_display(),
                    "is_email_ticket": is_email_ticket,
                }

                return JsonResponse(data)
            else:
                return JsonResponse({"error": "Ticket not found"}, status=404)
    return JsonResponse({"error": "Invalid request"}, status=400)

@login_required
def ticket_home(request):
    if request.user.is_authenticated and request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    mytickets = (
        Ticket.objects
        .filter(user=request.user, status='open')
        .select_related('ticket_type', 'assigned_team', 'user')
        .order_by('-created_at')
    )

    if request.user.is_superuser:
        myteamticketers = (
            Ticket.objects
            .filter(status='open')
            .select_related('ticket_type', 'assigned_team', 'user')
            .order_by('-created_at')
        )
    else:
        if request.user.mbt_team:
            myteamticketers = (
                Ticket.objects
                .filter(
                    (
                        Q(ticket_type__other_team=request.user.mbt_team) |
                        Q(assigned_team=request.user.mbt_team)
                    ) & Q(status='open')
                )
                .select_related('ticket_type', 'assigned_team', 'user')
                .order_by('-created_at')
            )
        else:
            myteamticketers = Ticket.objects.none()

    unread_notifications = (
        Notification.objects.filter(user=request.user, is_read=False).order_by('-created_at')[:20]
    )

    return render(request, "ticket_home.html", {"mytickets": mytickets, "myteamticketers": myteamticketers, "unread_notifications": unread_notifications})

@login_required
def ticket_messages_api(request, ticket_id):
    if request.user.is_authenticated and request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    assigned_teams = [request.user.mbt_team] if request.user.mbt_team else []

    ticket_qs = Ticket.objects.select_related('ticket_type', 'user', 'assigned_team')

    if request.user.is_superuser:
        ticket = get_object_or_404(ticket_qs, id=ticket_id)
    else:
        ticket = get_object_or_404(
            ticket_qs.filter(
                Q(status='open') & (
                    Q(user=request.user) |
                    Q(ticket_type__other_team__in=assigned_teams) |
                    Q(assigned_team__in=assigned_teams)
                )
            ).distinct(),
            id=ticket_id
        )

    if request.method == "POST":
        content = request.POST.get("content")
        file = request.FILES.get("file")
        if content or file:
            ticket_message = TicketMessage.objects.create(
                ticket=ticket,
                sender=request.user,
                content=content,
                files=file  # this saves the file to the model's storage
            )
            # Notify the ticket owner when staff reply (in-site + email).
            try:
                from .notifications import is_staff_reply, notify_staff_reply
                if is_staff_reply(ticket, sender=request.user):
                    notify_staff_reply(ticket, sender_display_name=request.user.username, content=content)
            except Exception:
                logger.exception("Failed to send staff-reply notification for ticket %s", ticket.id)

            file_link = ""

            if ticket_message.files:
                file_link = f"{ticket_message.files.url}?raw=1"

            data = {
                "channel_id": ticket.discord_channel_id,
                "send_by": request.user.username,
                "message": f"{content} \n\n {file_link}",
            }

            files = {}
            discord_status = None
            if not settings.DISABLE_JESS:
                try:
                    response = http_post(settings.DISCORD_BOT_API_URL + "/send-message", data=data, files=files)
                    discord_status = response.status_code
                except RequestException:
                    logger.exception("Failed to forward ticket message to Discord")
                    discord_status = None

            return JsonResponse({"status": "ok", "discord_status": discord_status})
        return JsonResponse({"status": "ok"})

    messages = (
        ticket.messages
        .select_related('sender')
        .only('id', 'username', 'content', 'files', 'created_at', 'sender__username')
        .order_by("created_at")
    )

    if ticket.sender_email:
        is_email_ticket = True
        user = {"email": ticket.sender_email}
    else:
        is_email_ticket = False
        user = {"username": ticket.user.username}

    data = {
        "info": [
            {
                "id": ticket.id,
                "status": ticket.get_status_display(),
                "priority": ticket.get_priority_display(),
                "is_email_ticket": is_email_ticket,
                **user,
            }
        ],
        "messages": [
            {
                "sender": username if (username := msg.username) else str(msg.sender),
                "sender_profile_url": profile_path_for(msg.sender) if msg.sender_id else None,
                "content": msg.content,
                "files": msg.files.url if msg.files else None,
                "created_at": timezone.localtime(msg.created_at).strftime("%H:%M")  # convert to local timezone
            } for msg in messages
        ]
    }
    return JsonResponse(data)

@csrf_exempt
def create_ticket_api_key_auth(request):
    if request.user.is_authenticated and request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    key = request.headers.get("Authorization")
    if not key:
        return JsonResponse({"error": "Missing Authorization header"}, status=401)
    
    user_key = UserKeys.objects.filter(session_key=key).first()
    user = user_key.user if user_key else None

    if not user:
        return JsonResponse({"error": "Invalid API key"}, status=403)
    
    if request.method == "POST":
        message = request.POST.get("message")
        sender_email = request.POST.get("sender_email")

        ticket = Ticket.objects.create(
            sender_email=sender_email,
        )

        user = CustomUser.objects.filter(email=sender_email).first()
        if user:
            ticket.user = user
        else:
            ticket.user = None

        ticket.priority = "medium"  # <- Set default here
        ticket.ticket_type = TicketType.objects.filter(id=4).first()
        ticket.save()

        # Create first message
        TicketMessage.objects.create(
            ticket=ticket,
            username=user.username if user else sender_email,
            content=message
        )

        data = {
            "channel_name": f"mbt-ticket-{ticket.id}",
            "category_id": ticket.ticket_type.discord_category_id,
        }

        if not settings.DISABLE_JESS:
            try:
                response = http_post(settings.DISCORD_BOT_API_URL + "/create-channel", data=data)
                try:
                    resp_json = response.json()
                except ValueError:
                    logger.warning("Discord bot returned non-JSON: %s", response.text)
                    return JsonResponse(
                        {"error": "Discord bot returned invalid JSON", "raw": response.text},
                        status=500
                    )
                ticket.discord_channel_id = resp_json.get("channel_id")
                ticket.save()
            except RequestException:
                logger.exception("Failed to create Discord channel for ticket %s", ticket.id)

        data = {
            "channel_id": ticket.discord_channel_id,
            "send_by": request.user.username,
            "message": f"This ticket was opened on the website to close please go to https://www.mybustimes.cc/tickets/{ticket.id}/ \n\n {message}",
        }

        files = {}

        if not settings.DISABLE_JESS:
            try:
                http_post(settings.DISCORD_BOT_API_URL + "/send-message", data=data, files=files)
            except RequestException:
                logger.exception("Failed to send Discord message for ticket %s", ticket.id)

        return JsonResponse({"status": "ok"})

    return JsonResponse({"error": "Invalid method"}, status=405)

@csrf_exempt
def ticket_messages_api_key_auth(request, ticket_id):
    if request.user.is_authenticated and request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    key = request.headers.get("Authorization")
    if not key:
        return JsonResponse({"error": "Missing Authorization header"}, status=401)

    user_key = UserKeys.objects.filter(session_key=key).first()
    user = user_key.user if user_key else None

    if not user:
        return JsonResponse({"error": "Invalid API key"}, status=403)

    assigned_teams = [user.mbt_team] if user.mbt_team else []

    if request.user.is_superuser:
        ticket = get_object_or_404(Ticket, id=ticket_id)
    else:
        ticket = get_object_or_404(
            Ticket.objects.filter(status='open'),
            id=ticket_id
        )

    if request.method == "POST":
        content = None
        sender_username = user.username  # default
        file = None

        if request.content_type == "application/json":
            try:
                body = json.loads(request.body)
                content = body.get("content")
                sender_username = body.get("sender_username")
            except json.JSONDecodeError:
                return JsonResponse({"error": "Invalid JSON"}, status=400)
        else:
            content = request.POST.get("content")
            sender_username = request.POST.get("sender_username")
            file = request.FILES.get("files")

        if not content and not file:
            return JsonResponse({"error": "No content or file provided"}, status=400)

        if sender_username:
            matched = CustomUser.objects.filter(discord_username=sender_username).first()
            if matched is not None:
                sender_username = matched.username

        TicketMessage.objects.create(
            ticket=ticket,
            sender=user,
            username=sender_username,
            content=content,
            files=file
        )

        # Notify the ticket owner when staff reply via Discord (in-site + email).
        try:
            from .notifications import is_staff_reply, notify_staff_reply
            if is_staff_reply(ticket, sender=user, sender_username=sender_username):
                notify_staff_reply(
                    ticket,
                    sender_display_name=sender_username or user.username,
                    content=content,
                )
        except Exception:
            logger.exception("Failed to send staff-reply notification for ticket %s", ticket.id)

        return JsonResponse({"status": "ok"})

    return JsonResponse({"error": "Invalid method"}, status=405)


from django.http import HttpResponseNotAllowed

@login_required
def close_ticket(request, ticket_id):
    if request.user.is_authenticated and request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    # Only allow POST
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    assigned_teams = [request.user.mbt_team] if request.user.mbt_team else []

    if request.user.is_superuser:
        ticket = get_object_or_404(Ticket, id=ticket_id)
    else:
        ticket = get_object_or_404(
            Ticket.objects.filter(
                Q(status='open') & (
                    Q(user=request.user) |
                    Q(ticket_type__other_team__in=assigned_teams) |
                    Q(assigned_team__in=assigned_teams)
                )
            ).distinct(),
            id=ticket_id
        )

    ticket.status = "closed"
    ticket.save()

    try:
        if not settings.DISABLE_JESS:
            http_post(
                settings.DISCORD_BOT_API_URL + "/delete-channel",
                data={"channel_id": ticket.discord_channel_id},
                timeout=5
            )
    except RequestException as e:
        # optional: log error so you know why channel wasn't deleted
        print(f"Failed to delete Discord channel: {e}")
        return JsonResponse({"error": "Failed to delete Discord channel"}, status=500)

    return redirect("ticket_detail", ticket_id=ticket.id)

def ticket_detail(request, ticket_id):
    if request.user.is_authenticated and request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    
    if not request.user.is_authenticated:
        return redirect(f'/ticket/{ticket_id}/meta')

    # Ensure assigned_team is iterable
    assigned_teams = [request.user.mbt_team] if request.user.mbt_team else []

    if request.method == "POST":
        priority = request.POST.get("priority")
        if priority:
            ticket = get_object_or_404(Ticket, id=ticket_id)
            ticket.priority = priority
            ticket.save()

    if request.user.is_superuser:
        ticket = get_object_or_404(Ticket, id=ticket_id)
    else:
        ticket = get_object_or_404(
            Ticket.objects.filter(
                Q(status='open') & (
                    Q(user=request.user) |
                    Q(ticket_type__other_team__in=assigned_teams) |
                    Q(assigned_team__in=assigned_teams)
                )
            ).distinct(),
            id=ticket_id
        )

    if request.user.mbt_team == ticket.assigned_team or request.user.mbt_team in ticket.ticket_type.other_team.all() or request.user.is_superuser:
        is_admin = True
    else:
        is_admin = False

    # Mark this ticket's notifications as read for the owner viewing it.
    try:
        from .notifications import _ticket_url
        Notification.objects.filter(
            user=request.user, is_read=False, url=_ticket_url(ticket.id)
        ).update(is_read=True)
    except Exception:
        logger.exception("Failed to mark ticket notifications as read for ticket %s", ticket.id)

    return render(request, "ticket_detail.html", {"ticket": ticket, "is_admin": is_admin, "is_closed": ticket.status == 'closed'})


@login_required
def notification_list(request):
    if request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    notifications = (
        Notification.objects.filter(user=request.user).order_by('-created_at')[:100]
    )
    unread_count = Notification.objects.filter(user=request.user, is_read=False).count()
    return render(request, "ticket_notifications.html", {
        "notifications": notifications,
        "unread_count": unread_count,
    })


@login_required
def notification_mark_read(request):
    if request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    if request.method != "POST":
        return redirect("ticket_notifications")
    notification_id = request.POST.get("notification_id")
    qs = Notification.objects.filter(user=request.user, is_read=False)
    if notification_id:
        qs = qs.filter(id=notification_id)
    qs.update(is_read=True)
    redirect_to = request.POST.get("next") or reverse("ticket_notifications")
    return redirect(redirect_to)


def notification_unread_count(request):
    # No @login_required: a redirect to /account/login/ from this background
    # poll resets the 2FA login wizard mid-login ("Captcha validation failed").
    if not request.user.is_authenticated:
        return JsonResponse({"unread": 0})
    count = Notification.objects.filter(user=request.user, is_read=False).count()
    return JsonResponse({"unread": count})

def ticket_meta_details(request, ticket_id):
    if request.user.is_authenticated and request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    
    if request.user.is_authenticated:
        return redirect(f'/tickets/{ticket_id}/')
    
    ticket = get_object_or_404(Ticket, id=ticket_id)
    print(ticket_id)
    data = {
        "id": ticket_id,
        "status": ticket.get_status_display(),
        "priority": ticket.get_priority_display(),
        "created_at": timezone.localtime(ticket.created_at).strftime("%Y-%m-%d %H:%M"),
        "updated_at": timezone.localtime(ticket.updated_at).strftime("%Y-%m-%d %H:%M"),
        "ticket_type": ticket.ticket_type.type_name,
        "assigned_team": ticket.assigned_team.name if ticket.assigned_team else None,
        "user": {
            "username": ticket.user.username if ticket.user else None,
            "email": ticket.sender_email if ticket.sender_email else (ticket.user.email if ticket.user else None),
        }
    }
    print(data)
    return render(request, "ticket_meta_details.html", {"data": data})

@login_required
@ratelimit(key='ip', method='POST', rate='2/h', block=True)
def create_ticket(request):
    if request.user.is_authenticated and request.user.banned_from.filter(name='tickets').exists():
        return redirect('ticket_banned')
    if request.method == "POST":
        form = TicketForm(request.POST)
        if form.is_valid():
            ticket = form.save(commit=False)
            ticket.user = request.user
            ticket.assigned_team = ticket.ticket_type.team
            ticket.priority = "medium"  # <- Set default here
            ticket.save()

            # Create first message
            TicketMessage.objects.create(
                ticket=ticket,
                sender=request.user,
                content=form.cleaned_data['message']
            )

            data = {
                "channel_name": f"mbt-ticket-{ticket.id}",
                "category_id": ticket.ticket_type.discord_category_id,
            }

            if not settings.DISABLE_JESS:
                try:
                    response = http_post(settings.DISCORD_BOT_API_URL + "/create-channel", data=data)
                    ticket.discord_channel_id = response.json().get("channel_id")
                    ticket.save()
                except (RequestException, ValueError):
                    logger.exception("Failed to create Discord channel for ticket %s", ticket.id)

            data = {
                "channel_id": ticket.discord_channel_id,
                "send_by": request.user.username,
                "message": f"This ticket was opened on the website to close please go to https://www.mybustimes.cc/tickets/{ticket.id}/meta/ \n\n {form.cleaned_data['message']}",
            }

            files = {}

            if not settings.DISABLE_JESS:
                try:
                    http_post(settings.DISCORD_BOT_API_URL + "/send-message", data=data, files=files)
                except RequestException:
                    logger.exception("Failed to send Discord message for ticket %s", ticket.id)

            return redirect("ticket_detail", ticket_id=ticket.id)
        else:
            logger.warning("Ticket creation form invalid: %s", form.errors)
    else:
        form = TicketForm()

    return render(request, "create_ticket.html", {"form": form})


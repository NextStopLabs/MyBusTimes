from django.contrib import admin
from .models import AltLink, Ban, BanAppeal, ModEvent, SharedIP, Warning


@admin.register(Ban)
class BanAdmin(admin.ModelAdmin):
    list_display = ('id', 'kind', 'scope', 'feature', 'user', 'ip_address',
                    'short_fp', 'active', 'expires_at', 'created_at', 'source')
    list_filter = ('kind', 'scope', 'active', 'source', 'feature')
    search_fields = ('user__username', 'ip_address', 'fingerprint', 'reason')
    raw_id_fields = ('user', 'created_by', 'lifted_by')
    date_hierarchy = 'created_at'

    def short_fp(self, obj):
        return (obj.fingerprint or '')[:12]
    short_fp.short_description = 'Fingerprint'


@admin.register(Warning)
class WarningAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'points', 'reason', 'word', 'cleared',
                    'created_at', 'triggered_ban')
    list_filter = ('cleared', 'created_at')
    search_fields = ('user__username', 'reason', 'matched_text')
    raw_id_fields = ('user', 'created_by', 'cleared_by', 'word', 'triggered_ban')
    date_hierarchy = 'created_at'


@admin.register(ModEvent)
class ModEventAdmin(admin.ModelAdmin):
    list_display = ('id', 'subject', 'action', 'actor', 'created_at', 'details')
    list_filter = ('action', 'created_at')
    search_fields = ('subject__username', 'details', 'ip_address')
    raw_id_fields = ('subject', 'actor', 'ban', 'warning')
    date_hierarchy = 'created_at'


@admin.register(AltLink)
class AltLinkAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'linked_user', 'link_type', 'dismissed',
                    'auto_created', 'created_at')
    list_filter = ('link_type', 'dismissed', 'auto_created')
    search_fields = ('user__username', 'linked_user__username', 'detail')
    raw_id_fields = ('user', 'linked_user')


@admin.register(BanAppeal)
class BanAppealAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'contact_email', 'status', 'created_at',
                    'decided_by', 'decided_at')
    list_filter = ('status', 'created_at')
    search_fields = ('user__username', 'contact_email', 'message',
                     'ban_reason_snapshot', 'ip_address')
    raw_id_fields = ('user', 'ban', 'decided_by')
    readonly_fields = ('created_at', 'decided_at')
    date_hierarchy = 'created_at'


@admin.register(SharedIP)
class SharedIPAdmin(admin.ModelAdmin):
    list_display = ('ip_address', 'kind', 'note', 'created_by', 'created_at')
    list_filter = ('kind', 'created_at')
    search_fields = ('ip_address', 'note')
    raw_id_fields = ('created_by',)
    date_hierarchy = 'created_at'

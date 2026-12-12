from django.contrib import admin
from django import forms
from .models import bannedWord, whitelistedWord

# Register your models here.

class BannedWordAdminForm(forms.ModelForm):
    ban_all = forms.BooleanField(
        label='Select all ban types',
        required=False,
        help_text='Tick to enable this word for search, operator names, group names, and usernames.',
    )

    class Meta:
        model = bannedWord
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        scope_fields = bannedWord.SCOPE_FIELD_MAP.values()
        self.fields['ban_all'].initial = all(
            self.initial.get(field, self.instance.pk is None) for field in scope_fields
        )
        # 0 = block/remove with no warning and no points. Empty = default 1.
        if 'warning_points' in self.fields:
            self.fields['warning_points'].min_value = 0
            self.fields['warning_points'].help_text = (
                'Warning points added per hit. Reaching the site threshold auto-bans. '
                'Set to 0 to block/remove the word with no warning and no points.'
            )

    def save(self, commit=True):
        instance = super().save(commit=False)
        if instance.warning_points is None:
            instance.warning_points = 1
        if self.cleaned_data.get('ban_all'):
            for field in bannedWord.SCOPE_FIELD_MAP.values():
                setattr(instance, field, True)
        if commit:
            instance.save()
            self.save_m2m()
        return instance

@admin.register(bannedWord)
class BannedWordAdmin(admin.ModelAdmin):
    form = BannedWordAdminForm
    list_display = (
        'word',
        'warning_points',
        'ban_duration_days',
        'insta_ban',
        'ban_search',
        'ban_operator_name',
        'ban_group_name',
        'ban_username',
    )
    list_filter = (
        'ban_search',
        'ban_operator_name',
        'ban_group_name',
        'ban_username',
    )
    fieldsets = (
        (None, {
            'fields': ('word', 'warning_points', 'ban_duration_days'),
        }),
        ('Ban types', {
            'fields': (
                'ban_all',
                'ban_search',
                'ban_operator_name',
                'ban_group_name',
                'ban_username',
            ),
        }),
        ('Legacy', {
            'classes': ('collapse',),
            'fields': ('insta_ban',),
        }),
    )

    class Media:
        js = ('words/admin_bannedword.js',)

@admin.register(whitelistedWord)
class WhitelistedWordAdmin(admin.ModelAdmin):
    list_display = ('word',)

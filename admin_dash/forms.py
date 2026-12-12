from django import forms
from main.models import ad
from fleet.models import liverie, reservedOperatorName, vehicleType

def reserved_operator_name_message(reservation):
    return f"This operator name ({reservation.operator_name}) is reserved, if you think this is a mistake please open a ticket via discord or on the site"

class AdForm(forms.ModelForm):
    class Meta:
        model = ad
        fields = '__all__'  # or list specific fields like ['title', 'image', 'link']

class LiveryForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        self.request_user = kwargs.pop('request_user', None)
        super().__init__(*args, **kwargs)

    class Meta:
        model = liverie
        fields = '__all__'
        widgets = {
            'name': forms.TextInput(attrs={'class': 'sp-input'}),
            'colour': forms.TextInput(attrs={'class': 'sp-input sp-input-mono', 'spellcheck': 'false'}),
            'left_css': forms.Textarea(attrs={'class': 'sp-textarea sp-input-mono', 'rows': 3, 'spellcheck': 'false', 'oninput': 'updatePreview(this)'}),
            'right_css': forms.Textarea(attrs={'class': 'sp-textarea sp-input-mono', 'rows': 3, 'spellcheck': 'false', 'oninput': 'updatePreview(this)'}),
            'text_colour': forms.TextInput(attrs={'class': 'sp-input sp-input-mono', 'spellcheck': 'false', 'oninput': 'updatePreview(this)'}),
            'stroke_colour': forms.TextInput(attrs={'class': 'sp-input sp-input-mono', 'spellcheck': 'false', 'oninput': 'updatePreview(this)'}),
            'updated_at': forms.TextInput(attrs={'class': 'sp-input', 'readonly': 'readonly'}),
            'added_by': forms.Select(attrs={'class': 'sp-select'}),
            'aproved_by': forms.Select(attrs={'class': 'sp-select'}),
        }

    def clean_name(self):
        name = self.cleaned_data['name']
        reservation = reservedOperatorName.blocking_reservation_for_user(name, self.request_user)
        if reservation:
            raise forms.ValidationError(reserved_operator_name_message(reservation))
        return name

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('published') and cleaned.get('declined'):
            raise forms.ValidationError(
                "A livery can't be both published and declined — untick one of them."
            )
        return cleaned

class VehicleForm(forms.ModelForm):
    class Meta:
        model = vehicleType
        fields = ['type_name', 'double_decker', 'active', 'hidden', 'type', 'fuel', 'aproved_by']
    


from django import forms
from django.contrib.auth.forms import UserCreationForm, AuthenticationForm
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError

from .models import User


class CustomUserCreationForm(UserCreationForm):

    first_name = forms.CharField(
        label="Nombre",
        max_length=150,
        required=True
    )

    last_name = forms.CharField(
        label="Apellido",
        max_length=150,
        required=True
    )

    class Meta(UserCreationForm.Meta):
        model = User
        fields = (
            'username',
            'first_name',
            'last_name',
            'email',
        )


class CustomAuthenticationForm(AuthenticationForm):

    username = forms.CharField(
        label="Nombre de usuario o correo electrónico",
        widget=forms.TextInput(attrs={
            'placeholder': 'Usuario o correo electrónico',
            'autocomplete': 'username',
            'class': 'auth-input'
        })
    )

    password = forms.CharField(
        label="Contraseña",
        strip=False,
        widget=forms.PasswordInput(attrs={
            'placeholder': 'Tu contraseña',
            'autocomplete': 'current-password',
            'class': 'auth-input'
        })
    )

    def clean(self):
        username = self.cleaned_data.get('username')
        password = self.cleaned_data.get('password')

        if username and password and '@' in username:
            UserModel = get_user_model()

            users = UserModel._default_manager.filter(
                email__iexact=username
            )

            if users.count() == 1:
                username = users.first().get_username()
                self.cleaned_data['username'] = username

            elif users.count() > 1:
                raise ValidationError(
                    "No se puede identificar una cuenta única con ese correo."
                )

        return super().clean()


class UserProfileForm(forms.ModelForm):

    class Meta:
        model = User
        fields = [
            'first_name',
            'last_name',
            'email',
            'telephone'
        ]

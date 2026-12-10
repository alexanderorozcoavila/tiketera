
from django.urls import reverse_lazy
from django.views.generic.edit import CreateView
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.shortcuts import render, redirect
from django.contrib import messages

from .forms import (
    CustomUserCreationForm,
    UserProfileForm,
    CustomAuthenticationForm
)


class RegisterView(CreateView):
    form_class = CustomUserCreationForm
    success_url = reverse_lazy('login')
    template_name = 'registration/register.html'


class CustomLoginView(LoginView):
    authentication_form = CustomAuthenticationForm
    template_name = 'registration/login.html'
    redirect_authenticated_user = True


@login_required
def profile_view(request):
    if request.method == 'POST':
        form = UserProfileForm(request.POST, instance=request.user)

        if form.is_valid():
            form.save()
            messages.success(
                request,
                'Perfil actualizado correctamente.'
            )
            return redirect('profile')

    else:
        form = UserProfileForm(instance=request.user)

    return render(
        request,
        'users/profile.html',
        {'form': form}
    )

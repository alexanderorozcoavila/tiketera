from django.urls import path
from .views import RegisterView, profile_view
from .views import CustomLoginView
urlpatterns = [
    path('register/', RegisterView.as_view(), name='register'),
    path('profile/', profile_view, name='profile'),
    path('login/', CustomLoginView.as_view(), name='login'),
]



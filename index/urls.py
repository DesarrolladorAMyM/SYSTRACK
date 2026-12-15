from django.urls import path 
from . import views 

from django.conf import settings
from django.conf.urls.static import static

# rutas 

urlpatterns=[
     path('', views.Login, name='login'),
    path('logout/', views.Logout, name='logout'),
    path('recuperar/', views.RecuperarPassword, name='recuperar_password'),
    path('restablecer/<uidb64>/<token>/', views.RestablecerPassword, name='restablecer_password'),

]
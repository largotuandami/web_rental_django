from django.urls import path
from . import views

urlpatterns = [
    path('rent/<str:bike_id>/', views.rent_bike_view, name='rent_bike'),
    path('say/<str:dryer_id>/', views.rent_dryer_view, name='rent_dryer'),
    path('webhook/payment/', views.payment_webhook, name='payment_webhook'),
    path('api/sync/<str:bike_id>/', views.esp32_sync_api, name='esp32_sync_api'),
    path('api/status/<str:bike_id>/', views.bike_status_api, name='bike_status_api'),
    path('api/gps/<str:bike_id>/', views.gps_update_api, name='gps_update_api'),
    path('api/qr/<str:bike_id>/', views.bike_qr_image_api, name='bike_qr_image_api'),
    path('api/dryer/sync/<str:dryer_id>/', views.dryer_sync_api, name='dryer_sync_api'),
    path('api/dryer/status/<str:dryer_id>/', views.dryer_status_api, name='dryer_status_api'),
    path('api/dryer/qr/<str:dryer_id>/', views.dryer_qr_image_api, name='dryer_qr_image_api'),
]
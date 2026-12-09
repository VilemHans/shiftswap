from django.urls import path
from . import views

urlpatterns = [
    path('', views.dashboard, name='dashboard'),
    path('api/calendar-events/', views.calendar_events, name='calendar_events'),
    path('api/calendar-events/<int:shift_id>/move/', views.move_calendar_shift, name='move_calendar_shift'),
    path('offer/<int:shift_id>/', views.offer_shift, name='offer_shift'),
    path('cancel-offer/<int:shift_id>/', views.cancel_offer, name='cancel_offer'),
    path('cancel-direct-offer/<int:request_id>/', views.cancel_direct_offer, name='cancel_direct_offer'),
    path('request/<int:shift_id>/', views.request_shift, name='request_shift'),
    path('cancel-request/<int:shift_id>/', views.cancel_request, name='cancel_request'),
    path('approve/<int:request_id>/', views.approve_request, name='approve_request'),
    path('reject/<int:request_id>/', views.reject_request, name='reject_request'),
    path('create-shift/', views.create_shift, name='create_shift'),
    path('update-shift/<int:shift_id>/', views.update_shift, name='update_shift'),
    path('delete-shift/<int:shift_id>/', views.delete_shift, name='delete_shift'),
    path('profile/update/', views.update_profile, name='update_profile'),
    path('password/change/', views.password_change, name='password_change'),
    path('password/reset/', views.password_reset, name='password_reset'),
    path('employee/create/', views.create_employee, name='create_employee'),
    path('employee/<int:user_id>/manage/', views.manage_employee, name='manage_employee'),
    path('position/create/', views.create_position, name='create_position'),
    path('position/<int:position_id>/delete/', views.delete_position, name='delete_position'),
    path('company/settings/', views.update_company_settings, name='update_company_settings'),
    path('notifications/read/', views.mark_notifications_read, name='notifications_read'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
]

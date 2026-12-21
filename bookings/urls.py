from django.urls import path

from bookings.lifecycle_views import (
    BookingExtensionListCreateView,
    BookingExtensionModifyView,
    BookingExtensionWithdrawView,
    CurrentMeetingView,
    FinishMeetingView,
    StartMeetingView,
)
from bookings.note_views import MemberMeetingNoteView
from bookings.reschedule_views import (
    BookingRescheduleAvailabilityView,
    BookingRescheduleRequestListCreateView,
    BookingRescheduleRequestModifyView,
    BookingRescheduleRequestWithdrawView,
)
from bookings.views import (
    BookingListCreateView,
    CancelOwnPendingBookingView,
    MyTeamRequestsView,
    ScheduleListView,
)

urlpatterns = [
    path("", BookingListCreateView.as_view(), name="booking-list-create"),
    path("schedule/", ScheduleListView.as_view(), name="booking-schedule"),
    path("schedule", ScheduleListView.as_view(), name="booking-schedule-no-slash"),
    path("my-requests/", MyTeamRequestsView.as_view(), name="booking-my-requests"),
    path("my-requests", MyTeamRequestsView.as_view(), name="booking-my-requests-no-slash"),
    path("current-meeting/", CurrentMeetingView.as_view(), name="booking-current-meeting"),
    path("current-meeting", CurrentMeetingView.as_view(), name="booking-current-meeting-no-slash"),
    path(
        "<int:booking_id>/cancel/",
        CancelOwnPendingBookingView.as_view(),
        name="booking-cancel",
    ),
    path(
        "<int:booking_id>/cancel",
        CancelOwnPendingBookingView.as_view(),
        name="booking-cancel-no-slash",
    ),
    path(
        "<int:booking_id>/start/",
        StartMeetingView.as_view(),
        name="booking-start",
    ),
    path(
        "<int:booking_id>/start",
        StartMeetingView.as_view(),
        name="booking-start-no-slash",
    ),
    path(
        "<int:booking_id>/finish/",
        FinishMeetingView.as_view(),
        name="booking-finish",
    ),
    path(
        "<int:booking_id>/finish",
        FinishMeetingView.as_view(),
        name="booking-finish-no-slash",
    ),
    path(
        "<int:booking_id>/extensions/",
        BookingExtensionListCreateView.as_view(),
        name="booking-extensions",
    ),
    path(
        "<int:booking_id>/extensions",
        BookingExtensionListCreateView.as_view(),
        name="booking-extensions-no-slash",
    ),
    path(
        "<int:booking_id>/extensions/<int:extension_id>/",
        BookingExtensionModifyView.as_view(),
        name="booking-extension-modify",
    ),
    path(
        "<int:booking_id>/extensions/<int:extension_id>",
        BookingExtensionModifyView.as_view(),
        name="booking-extension-modify-no-slash",
    ),
    path(
        "<int:booking_id>/extensions/<int:extension_id>/withdraw/",
        BookingExtensionWithdrawView.as_view(),
        name="booking-extension-withdraw",
    ),
    path(
        "<int:booking_id>/extensions/<int:extension_id>/withdraw",
        BookingExtensionWithdrawView.as_view(),
        name="booking-extension-withdraw-no-slash",
    ),
    path(
        "<int:booking_id>/reschedule-availability/",
        BookingRescheduleAvailabilityView.as_view(),
        name="booking-reschedule-availability",
    ),
    path(
        "<int:booking_id>/reschedule-availability",
        BookingRescheduleAvailabilityView.as_view(),
        name="booking-reschedule-availability-no-slash",
    ),
    path(
        "<int:booking_id>/reschedule-requests/",
        BookingRescheduleRequestListCreateView.as_view(),
        name="booking-reschedule-requests",
    ),
    path(
        "<int:booking_id>/reschedule-requests",
        BookingRescheduleRequestListCreateView.as_view(),
        name="booking-reschedule-requests-no-slash",
    ),
    path(
        "<int:booking_id>/reschedule-requests/<int:request_id>/",
        BookingRescheduleRequestModifyView.as_view(),
        name="booking-reschedule-request-modify",
    ),
    path(
        "<int:booking_id>/reschedule-requests/<int:request_id>",
        BookingRescheduleRequestModifyView.as_view(),
        name="booking-reschedule-request-modify-no-slash",
    ),
    path(
        "<int:booking_id>/reschedule-requests/<int:request_id>/withdraw/",
        BookingRescheduleRequestWithdrawView.as_view(),
        name="booking-reschedule-request-withdraw",
    ),
    path(
        "<int:booking_id>/reschedule-requests/<int:request_id>/withdraw",
        BookingRescheduleRequestWithdrawView.as_view(),
        name="booking-reschedule-request-withdraw-no-slash",
    ),
    path(
        "<int:booking_id>/notes/me/",
        MemberMeetingNoteView.as_view(),
        name="booking-note-me",
    ),
    path(
        "<int:booking_id>/notes/me",
        MemberMeetingNoteView.as_view(),
        name="booking-note-me-no-slash",
    ),
]
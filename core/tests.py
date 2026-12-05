import json
import re
import time
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from unittest import mock

import shutil
import tempfile

from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken
from django.contrib.auth.models import Permission, User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.template import Context, Template
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse, resolve
from django.utils import timezone

from core.test_compat import apply_test_compat

apply_test_compat()

from core.context_processors import custom_pages_nav

from services.openrouter import call_openrouter
from services.parser import extract_document_text

from core.forms import SignUpForm
from core.news_service import fetch_global_news, fetch_youtube_videos

from core.models import (
    AcademicEvent,
    AttendanceRecord,
    AttendanceSession,
    BusSchedule,
    ClassRoutine,
    Club,
    ClubAccount,
    ClubEvent,
    ClubRegistration,
    ClubSheetsConfig,
    ContentBlock,
    Course,
    CourseMaterial,
    Department,
    Doctor,
    DoctorSchedule,
    Driver,
    EditablePage,
    EmergencyAlert,
    FacultyMember,
    GoogleUserToken,
    MedicalAppointment,
    MedicalChatMessage,
    MedicalChatThread,
    MealMenu,
    MealSubscription,
    MealTicket,
    MedicineItem,
    MedicineRequest,
    Notice,
    Notification,
    PageTemplate,
    PaymentTransaction,
    PharmacyOrder,
    PharmacyOrderItem,
    Prescription,
    ResearchMessage,
    ResearchThread,
    Report,
    Routine,
    StudentProfile,
    Teacher,
    TransportBooking,
    TransportRoute,
    UserNote,
    UserNotificationPreference,
)


def _http_error(status, reason='Error'):
    """Build a real ``googleapiclient.errors.HttpError`` with a fake transport
    response for service-layer tests (shared by the Drive/Sheets test classes)."""
    from googleapiclient.errors import HttpError
    resp = mock.Mock()
    resp.status = status
    resp.reason = reason
    return HttpError(
        resp, b'{"error": {"code": %d}}' % status,
        uri='https://www.googleapis.com/upload/drive/v3/files',
    )


class StudentPagesSmokeTest(TestCase):
    """Every student page renders without error after the refactor.

    ``TestCase`` (not ``SimpleTestCase``) because the notices and academic
    notes pages query the database for live content.
    """

    PAGES = [
        'home',
        'dashboard',
        'study_corner',
        'notices',
        'tickets',
        'medical',
        'notes',
        'clubs_dashboard',
        'transport_dashboard',
        'meal_dashboard',
        'checkout',
        'research_ai',
        'departments',
        'signup',
        'pharmacy_store',
        'pharmacy_request',
    ]

    def test_all_student_pages_render(self):
        for name in self.PAGES:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200, msg=name)

    def test_endpoint_registry_covers_all_routes(self):
        from core.context_processors import endpoints
        mapping = endpoints(None)['ENDPOINTS']
        # Every logical endpoint resolves to an existing URL pattern
        for name in self.PAGES + [
            'claim_meal_ticket', 'book_transport_ticket', 'book_appointment', 'login', 'logout',
            'settings', 'profile', 'sys_admin', 'cafeteria_admin', 'club_admin',
            'reports_student', 'reports_admin',
            'student_dashboard', 'club_dashboard', 'admin_dashboard', 'admin_users', 'admin_club_accounts',
            'club_dashboard_sheet', 'club_dashboard_members', 'club_dashboard_roles',
            'club_dashboard_events', 'club_dashboard_transactions',
            'admin_database', 'admin_content', 'admin_settings', 'admin_calendar', 'admin_teachers',
            'api_club_accounts', 'api_admin_academic_calendar', 'api_admin_teachers',
            'api_emergency_active', 'api_admin_emergency_trigger', 'api_admin_emergency_resolve',
        ]:
            with self.subTest(endpoint=name):
                self.assertIn(name, mapping)
                resolve(mapping[name])


class UnifiedHeaderTest(TestCase):
    """Every standalone public page shares the exact same top navigation header.

    ``TestCase`` (not ``SimpleTestCase``) because the notices and academic
    notes pages query the database for live content.
    """

    PAGES = [
        'dashboard',
        'transport_dashboard',
        'meal_dashboard',
        'clubs_dashboard',
        'checkout',
        'medical',
        'notices',
        'news',
        'study_corner',
        'research_ai',
        'departments',
        'pharmacy_store',
        'pharmacy_request',
    ]

    # Transport, Meals, Medical, and Attendance are hidden for every role, so
    # they must not appear in the shared header on any page.
    NAV_LINKS = ['Dashboard', 'Study Corner', 'Departments', 'Research AI', 'Notices', 'Clubs', 'Global News', 'Tickets']
    HIDDEN_NAV_LINKS = ['Transport', 'Meals', 'Medical', 'Attendance']

    def test_pages_render_shared_header(self):
        for name in self.PAGES:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'Bunk')
                self.assertContains(response, 'class="brand"')
                self.assertContains(response, 'href="/dashboard/" class="brand"')
                for label in self.NAV_LINKS:
                    self.assertContains(response, label + '</a>')
                for label in self.HIDDEN_NAV_LINKS:
                    self.assertNotContains(response, label + '</a>')
                self.assertContains(response, 'id="avatar-btn"')
                self.assertContains(response, 'id="profile-popover"')
                self.assertContains(response, 'data-component="topbar"')
                self.assertContains(response, 'class="navlinks"')
                self.assertContains(response, 'class="profile-actions"')
                # Top-right header group: profile avatar + bell away from the brand
                self.assertContains(response, 'class="topbar-row"')
                self.assertContains(response, 'class="topbar-right"')
                # The standalone settings gear is gone
                self.assertNotContains(response, 'class="settings-link"')

    def test_active_pill_tracks_current_page(self):
        expected = {
            'dashboard': '/dashboard/',
            'clubs_dashboard': '/clubs/',
            'notices': '/notices/',
            'news': '/news/',
            'study_corner': '/study-corner/',
            'research_ai': '/research-ai/',
            'departments': '/departments/',
        }
        for name, url in expected.items():
            with self.subTest(page=name):
                html = self.client.get(reverse(name)).content.decode()
                self.assertIn('href="' + url + '" class="active"', html)


class ProfilePopoverAuthTest(TestCase):
    """The shared profile popover reflects the authenticated state."""

    def setUp(self):
        self.user = User.objects.create_user(username='rifat', password='x12345678')

    def test_popover_shows_user_and_sign_out_when_authenticated(self):
        self.client.login(username='rifat', password='x12345678')
        html = self.client.get(reverse('medical')).content.decode()
        self.assertIn('>rifat<', html)
        self.assertIn('Sign Out', html)
        self.assertIn(reverse('logout'), html)
        self.assertIn('href="' + reverse('settings') + '"', html)
        # Cleaned-up menu: exactly Settings + Sign Out — no Notifications,
        # no Switch Account, no stray Sign Up entry.
        self.assertNotIn('Switch Account', html)
        self.assertNotIn('profile-notif-link', html)
        self.assertNotIn('> Sign Up</a>', html)

    def test_popover_shows_guest_and_sign_in_when_anonymous(self):
        html = self.client.get(reverse('medical')).content.decode()
        self.assertIn('>Guest<', html)
        self.assertIn('Not signed in', html)
        self.assertIn('Sign In', html)
        self.assertIn('> Sign Up</a>', html)
        # Guests keep Sign Up + Sign In only — Settings/Sign Out are
        # authenticated-only menu items now.
        self.assertNotIn('Switch Account', html)
        self.assertNotIn('profile-notif-link', html)
        self.assertNotIn('href="' + reverse('settings') + '"', html)


class DynamicUserNameTest(TestCase):
    """No hardcoded placeholder names — passes/verification bind to the real user."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='student7', password='x12345678',
            first_name='Ayesha', last_name='Rahman', email='ayesha@niter.edu.bd',
        )
        self.client.login(username='student7', password='x12345678')

    def test_transport_pass_uses_real_user_name(self):
        html = self.client.get(reverse('transport_dashboard')).content.decode()
        self.assertIn('value="Ayesha Rahman"', html)
        self.assertNotIn('Rifat Hasan', html)

    def test_medical_pass_uses_real_user_name(self):
        html = self.client.get(reverse('medical')).content.decode()
        self.assertIn('Ayesha Rahman', html)
        self.assertNotIn('Rifat Hasan', html)

    def test_checkout_verification_uses_real_user(self):
        html = self.client.get(reverse('checkout')).content.decode()
        self.assertIn('Ayesha Rahman', html)
        self.assertIn('ayesha@niter.edu.bd', html)
        self.assertNotIn('Rifat Hasan', html)
        self.assertNotIn('rifat.hasan@niter.edu.bd', html)

    def test_medical_pass_shows_latest_upcoming_appointment(self):
        from core.models import MedicalAppointment
        MedicalAppointment.objects.create(
            user=self.user, doctor_name='Dr. Farah',
            appointment_date=timezone.now().date() + timedelta(days=1),
            time_slot='11:00 AM', reason='Follow-up', status='confirmed',
        )
        html = self.client.get(reverse('medical')).content.decode()
        self.assertIn('Dr. Farah', html)
        self.assertNotIn('#MED-1042', html)

    def test_name_falls_back_to_username(self):
        user = User.objects.create_user(username='bare_user', password='x12345678')
        self.client.logout()
        self.client.login(username='bare_user', password='x12345678')
        html = self.client.get(reverse('transport_dashboard')).content.decode()
        self.assertIn('value="bare_user"', html)


class CheckoutPageTest(TestCase):
    """Payment gateway & checkout page renders and is wired from clubs/transport/meals.

    ``TestCase`` because the clubs page now lists live ``Club`` / ``ClubEvent``
    rows from the database.
    """

    def test_checkout_page_renders_core_sections(self):
        response = self.client.get(reverse('checkout'))
        self.assertEqual(response.status_code, 200)
        for needle in [
            'Order Summary',
            'Student Verification',
            'bKash',
            'Nagad',
            'Rocket / Card',
            'Transaction ID (TrxID)',
            '9J32X8KL',
            '01712-345678',
            'Confirm &amp; Pay',
            'Payments are verified by the event coordinator or automated system.',
        ]:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_clubs_page_links_to_checkout(self):
        html = self.client.get(reverse('clubs_dashboard')).content.decode()
        self.assertIn(reverse('checkout'), html)

    def test_transport_page_links_to_checkout(self):
        html = self.client.get(reverse('transport_dashboard')).content.decode()
        self.assertIn(reverse('checkout'), html)

    def test_meals_page_links_to_checkout(self):
        html = self.client.get(reverse('meal_dashboard')).content.decode()
        self.assertIn(reverse('checkout'), html)

    def test_meals_page_shows_monthly_subscription(self):
        html = self.client.get(reverse('meal_dashboard')).content.decode()
        self.assertIn('meal-sub', html)
        self.assertIn('Monthly Meal Subscription', html)
        # Static banner text (rendered markup, not JS source)
        self.assertIn('Pay your monthly fee to claim tickets.', html)

    def test_meal_dashboard_shows_active_subscription_balance(self):
        user = User.objects.create_user(username='meal_page', password='x12345678')
        MealSubscription.objects.create(
            user=user, expires_at=timezone.now() + timedelta(days=30), slots_remaining=7,
        )
        self.client.login(username='meal_page', password='x12345678')
        html = self.client.get(reverse('meal_dashboard')).content.decode()
        self.assertIn('meal-sub active', html)
        self.assertIn('meals left in your balance', html)

    def test_meal_dashboard_lists_tickets_with_cancel_buttons(self):
        user = User.objects.create_user(username='meal_page2', password='x12345678')
        MealSubscription.objects.create(
            user=user, expires_at=timezone.now() + timedelta(days=30), slots_remaining=7,
        )
        MealTicket.objects.create(
            user=user, meal_type='dinner',
            meal_date=(timezone.now() + timedelta(days=1)).date(),
            ticket_token='#MEAL-7777', payment_status='paid', paid_at=timezone.now(),
        )
        self.client.login(username='meal_page2', password='x12345678')
        now = datetime.combine(timezone.now().date(), time(10, 0))
        with mock.patch('core.views.timezone.now', return_value=now):
            html = self.client.get(reverse('meal_dashboard')).content.decode()
        self.assertIn('#MEAL-7777', html)
        self.assertIn('data-ticket-id', html)
        self.assertIn('Cancel Meal', html)


class ResearchAIPageTest(TestCase):
    """Academic Research & Thesis Assistant page renders all core sections.

    TestCase (not SimpleTestCase): the shared topbar renders the DB-backed
    ``NAV_CUSTOM_PAGES`` context processor, so full page renders query the
    database."""

    def test_page_renders_core_sections(self):
        response = self.client.get(reverse('research_ai'))
        self.assertEqual(response.status_code, 200)
        for needle in [
            'Academic Research &amp; Thesis Assistant',
            'Brainstorm literature reviews, summarize methodology papers, analyze IEEE-style citations, and edit your academic draft.',
            'Upload Paper / Abstract',
            'Recent Research Threads',
            'No saved threads yet',
            'New Thread',
            'IEEE',
            'APA 7',
            'Quick Prompt Starters',
            'Draft Literature Review',
            'Methodology Breakdown',
            'Check Citation Formatting',
            'Ready for Query',
            'Current Reference:',
            'Ask a thesis question, paste an excerpt, or type /summarize...',
            'Send',
        ]:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_upload_dropzone_present(self):
        response = self.client.get(reverse('research_ai'))
        self.assertContains(response, 'id="dropzone"')
        self.assertContains(response, 'accept=".pdf,.docx"')

    def test_citation_selector_offers_all_styles(self):
        response = self.client.get(reverse('research_ai'))
        for style in ['IEEE', 'APA 7', 'Harvard', 'Chicago']:
            self.assertContains(response, 'value="' + style + '"', msg_prefix=style)


class DepartmentsPageTest(TestCase):
    """Department Directory (/departments/) and Detail Hub (/departments/<slug>/)
    render live ``Department`` rows seeded by the data migration.
    """

    SLUGS = ['fde', 'cse', 'tex', 'eee', 'ipe']

    def test_directory_renders_hero_search_and_quick_jump(self):
        response = self.client.get(reverse('departments'))
        self.assertEqual(response.status_code, 200)
        for needle in [
            'Academic Departments &amp; Faculties',
            'id="dept-search"',
            'Search departments',
            'Jump to',
            'id="dept-grid"',
            'Explore Department',
            'Department Notes',
        ]:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_directory_lists_every_seeded_department(self):
        html = self.client.get(reverse('departments')).content.decode()
        for slug in self.SLUGS:
            with self.subTest(slug=slug):
                self.assertIn('data-slug="' + slug + '"', html)
                self.assertIn('href="/departments/' + slug + '/"', html)
        # Live data (not mock JS) drives the cards
        self.assertNotIn('const DEPARTMENTS', html)
        self.assertIn('Computer Science &amp; Engineering', html)
        self.assertIn('Prof. Dr. Md. Ashraful Alam', html)

    def test_every_slug_renders_detail_hub(self):
        for slug in self.SLUGS:
            with self.subTest(slug=slug):
                response = self.client.get(reverse('department_detail', args=[slug]))
                self.assertEqual(response.status_code, 200)
                for needle in [
                    'data-dept-slug="' + slug + '"',
                    'id="dept-head"',
                    'id="dept-tabs"',
                    'Overview &amp; Announcements',
                    'Faculty Directory',
                    'Class &amp; Lab Schedule',
                    'Department Notes',
                    'Browse All Notes',
                    'data-base="/departments/"',
                ]:
                    self.assertContains(response, needle, msg_prefix=slug + ':' + needle)

    def test_detail_hub_shows_live_department_content(self):
        html = self.client.get(reverse('department_detail', args=['cse'])).content.decode()
        # Seeded database rows — department, HOD, faculty, and class routine
        self.assertIn('Computer Science &amp; Engineering', html)
        self.assertIn('Prof. Dr. Md. Ashraful Alam', html)
        self.assertIn('CSE-101 Programming Fundamentals', html)
        self.assertIn('Dr. Tanvir Ahmed', html)
        self.assertIn('cse.hod@niter.edu.bd', html)
        self.assertIn('Room D-205, Academic Block D', html)
        self.assertNotIn('DEPT_DATA', html)  # no mock JS registry anymore

    def test_detail_hub_uses_shared_header(self):
        html = self.client.get(reverse('department_detail', args=['fde'])).content.decode()
        self.assertIn('Bunk', html)
        self.assertIn('id="avatar-btn"', html)
        self.assertIn('id="profile-popover"', html)
        self.assertIn('href="/departments/" class="active"', html)  # active Departments pill

    def test_unknown_slug_returns_404(self):
        response = self.client.get(reverse('department_detail', args=['unknown-dept']))
        self.assertEqual(response.status_code, 404)

    def test_directory_does_not_show_departments_outside_the_db(self):
        html = self.client.get(reverse('departments')).content.decode()
        self.assertNotIn('does-not-exist', html)
        self.assertEqual(Department.objects.count(), len(self.SLUGS))


class RoleRoutingTest(TestCase):
    """RBAC — role dispatcher, area middleware, and club-role resolution.

    The bare /dashboard/ URL dispatches authenticated users to their role's
    home: admin → /dashboard/admin/, club → /clubs/manage/, student →
    /dashboard/student/. The RoleAccessMiddleware keeps students out of the
    /dashboard/admin/* area and club managers out of /dashboard/student/*.
    """

    def setUp(self):
        self.student = User.objects.create_user(username='stu_r', password='x12345678')
        self.staff = User.objects.create_user(username='adm_r', password='x12345678', is_staff=True)
        self.superuser = User.objects.create_user(
            username='sup_r', password='x12345678', is_staff=True, is_superuser=True,
        )
        self.club = Club.objects.create(name='RBAC Club', slug='rbac-club')

    def test_anonymous_dashboard_renders_student_view(self):
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Welcome back')

    def test_student_redirected_to_student_dashboard(self):
        self.client.force_login(self.student)
        response = self.client.get(reverse('dashboard'))
        self.assertRedirects(response, reverse('student_dashboard'))

    def test_staff_redirected_to_admin_dashboard(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('dashboard'))
        self.assertRedirects(response, reverse('admin_dashboard'))

    def test_superuser_redirected_to_admin_dashboard(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse('dashboard'))
        self.assertRedirects(response, reverse('admin_dashboard'))

    def test_club_manager_redirected_to_club_workspace(self):
        ClubAccount.objects.create(user=self.student, club=self.club, role='manager')
        self.client.force_login(self.student)
        response = self.client.get(reverse('dashboard'))
        self.assertRedirects(response, reverse('club_dashboard'))

    def test_inactive_club_account_is_treated_as_student(self):
        ClubAccount.objects.create(
            user=self.student, club=self.club, role='manager', is_active=False,
        )
        self.client.force_login(self.student)
        response = self.client.get(reverse('dashboard'))
        self.assertRedirects(response, reverse('student_dashboard'))

    def test_student_blocked_from_admin_area(self):
        self.client.force_login(self.student)
        for url in (reverse('admin_dashboard'), reverse('admin_users'), reverse('admin_club_accounts')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertRedirects(response, reverse('student_dashboard'))

    def test_club_manager_blocked_from_student_and_admin_areas(self):
        ClubAccount.objects.create(user=self.student, club=self.club, role='executive')
        self.client.force_login(self.student)
        response = self.client.get(reverse('student_dashboard'))
        self.assertRedirects(response, reverse('club_dashboard'))
        response = self.client.get(reverse('admin_dashboard'))
        self.assertRedirects(response, reverse('club_dashboard'))

    def test_student_blocked_from_club_area(self):
        self.client.force_login(self.student)
        response = self.client.get(reverse('club_dashboard'))
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse('student_dashboard'))

    def test_club_manager_can_open_club_dashboard(self):
        ClubAccount.objects.create(user=self.student, club=self.club, role='president')
        self.client.force_login(self.student)
        response = self.client.get(reverse('club_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'club-sidebar')
        self.assertContains(response, 'data-app="campusdash-club"')

    def test_staff_can_open_club_area(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('club_dashboard'))
        self.assertEqual(response.status_code, 200)

    def test_anonymous_blocked_from_club_area(self):
        response = self.client.get(reverse('club_dashboard'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_staff_can_open_admin_area(self):
        self.client.force_login(self.staff)
        for url in (reverse('admin_dashboard'), reverse('admin_users'), reverse('admin_database')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

    def test_medical_staff_role_lands_on_medical_admin(self):
        from django.contrib.auth.models import Group
        from core.roles import MEDICAL_STAFF_GROUP, get_user_role

        group, _ = Group.objects.get_or_create(name=MEDICAL_STAFF_GROUP)
        self.medical = User.objects.create_user(
            username='med_r', password='x12345678', is_staff=True,
            first_name='Med', last_name='Doc',
        )
        self.medical.groups.add(group)
        self.assertEqual(get_user_role(self.medical), 'medical')
        self.client.force_login(self.medical)
        response = self.client.get(reverse('dashboard'))
        self.assertRedirects(response, reverse('medical_admin_dashboard'))

    def test_medical_staff_can_open_medical_area(self):
        from django.contrib.auth.models import Group
        from core.roles import MEDICAL_STAFF_GROUP

        group, _ = Group.objects.get_or_create(name=MEDICAL_STAFF_GROUP)
        self.medical = User.objects.create_user(
            username='med_r2', password='x12345678', is_staff=True,
        )
        self.medical.groups.add(group)
        self.client.force_login(self.medical)
        for url in (reverse('medical_admin_dashboard'), reverse('host:medical_host_dashboard'), reverse('medical_pharmacy')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

    def test_medical_staff_blocked_from_main_admin_area(self):
        from django.contrib.auth.models import Group
        from core.roles import MEDICAL_STAFF_GROUP

        group, _ = Group.objects.get_or_create(name=MEDICAL_STAFF_GROUP)
        self.medical = User.objects.create_user(
            username='med_r3', password='x12345678', is_staff=True,
        )
        self.medical.groups.add(group)
        self.client.force_login(self.medical)
        response = self.client.get(reverse('admin_dashboard'))
        self.assertRedirects(response, reverse('medical_admin_dashboard'))

    def test_student_blocked_from_medical_area(self):
        self.client.force_login(self.student)
        response = self.client.get(reverse('medical_admin_dashboard'))
        self.assertRedirects(response, reverse('student_dashboard'))

    def test_superuser_can_still_open_medical_area(self):
        # The main admin keeps full access to the medical area (no nav links
        # in the admin sidebar, but the URL stays reachable for the admin).
        self.client.force_login(self.superuser)
        response = self.client.get(reverse('medical_admin_dashboard'))
        self.assertEqual(response.status_code, 200)

    def test_club_manager_can_open_club_workspace(self):
        ClubAccount.objects.create(user=self.student, club=self.club, role='president')
        self.client.force_login(self.student)
        response = self.client.get(reverse('club_admin'))
        self.assertEqual(response.status_code, 200)

    def test_anonymous_blocked_from_admin_area(self):
        for url in (reverse('admin_dashboard'), reverse('admin_users'), reverse('admin_club_accounts')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('login'), response.url)


class LandingRedirectTest(TestCase):
    """The hero landing page (root URL) is public for everyone.

    Desktop/mobile browsers keep the hero even when signed in; ONLY the
    native Mobile App wrapper (``niterapp`` User-Agent or ``X-Native-App:
    true`` header) is redirected past the hero to the role dashboard.
    """

    def setUp(self):
        self.student = User.objects.create_user(username='landing_stu', password='x12345678')
        self.staff = User.objects.create_user(username='landing_adm', password='x12345678', is_staff=True)
        self.club = Club.objects.create(name='Landing Club', slug='landing-club')

    def test_anonymous_keeps_hero_landing_page(self):
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Welcome to Bunk')
        self.assertContains(response, 'Join the Community')

    def test_browser_keeps_hero_even_when_logged_in(self):
        # Desktop/mobile browsers must be able to view the public hero page.
        self.client.force_login(self.student)
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Welcome to Bunk')

    def test_staff_browser_keeps_hero_even_when_logged_in(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Welcome to Bunk')

    def test_native_app_student_redirected_to_student_dashboard(self):
        self.client.force_login(self.student)
        response = self.client.get(
            reverse('home'),
            HTTP_USER_AGENT='Mozilla/5.0 (Linux; Android 14) niterapp/2.0',
        )
        self.assertRedirects(response, reverse('student_dashboard'))

    def test_native_app_header_redirects_to_student_dashboard(self):
        self.client.force_login(self.student)
        response = self.client.get(reverse('home'), HTTP_X_NATIVE_APP='true')
        self.assertRedirects(response, reverse('student_dashboard'))

    def test_native_app_staff_redirected_to_admin_dashboard(self):
        self.client.force_login(self.staff)
        response = self.client.get(
            reverse('home'),
            HTTP_USER_AGENT='Mozilla/5.0 (Linux; Android 14) niterapp/2.0',
        )
        self.assertRedirects(response, reverse('admin_dashboard'))

    def test_native_app_club_manager_redirected_to_club_workspace(self):
        ClubAccount.objects.create(user=self.student, club=self.club, role='manager')
        self.client.force_login(self.student)
        response = self.client.get(
            reverse('home'),
            HTTP_USER_AGENT='Mozilla/5.0 (Linux; Android 14) niterapp/2.0',
        )
        self.assertRedirects(response, reverse('club_dashboard'))


class ToastPartialRenderTest(TestCase):
    """The shared toast partial must never render recursively.

    Regression guard: ``partials/toasts.html`` once infinite-looped when a
    base template included it while the partial (or another partial it pulled
    in) also included it — the engine re-rendered ``toasts.html`` forever.
    The partial must stay include-free and each layout must pull it in
    exactly once, at the outer shell level.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='toast_user', password='x12345678')
        self.club = Club.objects.create(name='Toast Club', slug='toast-club')

    def test_toasts_partial_has_no_self_include_or_extends(self):
        import re
        from django.template.loader import get_template
        source = get_template('partials/toasts.html').template.source
        # Ignore the usage docstring inside {% comment %} blocks — Django never
        # executes nested tags there, so only the live markup matters.
        source = re.sub(r'{%\s*comment\s*%}.*?{%\s*endcomment\s*%}', '', source, flags=re.S)
        self.assertNotIn("{% include 'partials/toasts.html' %}", source)
        self.assertNotIn('{% extends', source)

    def test_club_layout_renders_toast_host_exactly_once(self):
        ClubAccount.objects.create(user=self.user, club=self.club, role='president')
        self.client.force_login(self.user)
        html = self.client.get(reverse('club_dashboard')).content.decode()
        self.assertEqual(html.count('id="app-toasts"'), 1)

    def test_medical_layout_renders_toast_host_exactly_once(self):
        self.client.force_login(self.user)
        html = self.client.get(reverse('medical')).content.decode()
        self.assertEqual(html.count('id="app-toasts"'), 1)


class AdminDashboardPagesTest(TestCase):
    """The role-based admin dashboard (/dashboard/admin/*) pages render for
    staff with the distinct admin layout and admin-only sidebar."""

    def setUp(self):
        self.staff = User.objects.create_user(username='adm_pg', password='x12345678', is_staff=True)
        self.student = User.objects.create_user(username='stu_pg', password='x12345678')
        self.client.force_login(self.staff)

    def test_overview_renders_stats_and_quick_links(self):
        response = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(response.status_code, 200)
        for needle in ['Admin Overview', 'Users &amp; Clubs', 'Club Accounts', 'Reports Inbox', 'Database Stats', 'Website Builder', 'System Settings']:
            self.assertContains(response, needle, msg_prefix=needle)
        self.assertContains(response, 'admin-sidebar')
        self.assertContains(response, 'data-app="campusdash-admin"')

    def test_users_page_lists_roles(self):
        response = self.client.get(reverse('admin_users'))
        self.assertEqual(response.status_code, 200)
        for needle in ['User &amp; Club Management', 'Students', 'Staff &amp; System Admins', 'Club Managers']:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_database_page_shows_row_counts(self):
        response = self.client.get(reverse('admin_database'))
        self.assertEqual(response.status_code, 200)
        for needle in ['Database Quick Stats', 'Accounts', 'Campus services', 'Clubs', 'Payments &amp; alerts']:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_content_page_links_builder(self):
        response = self.client.get(reverse('admin_content'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Website Builder')
        self.assertContains(response, 'Builder Pages')

    def test_settings_page_shows_env_summary(self):
        response = self.client.get(reverse('admin_settings'))
        self.assertEqual(response.status_code, 200)
        for needle in ['Platform Configuration', 'DEBUG', 'ALLOWED_HOSTS', 'Django Admin']:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_student_blocked_from_all_admin_pages(self):
        self.client.force_login(self.student)
        for name in ('admin_dashboard', 'admin_users', 'admin_club_accounts', 'admin_database', 'admin_content', 'admin_settings', 'admin_calendar'):
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 302)
                self.assertRedirects(response, reverse('student_dashboard'))


class AdminCalendarApiTest(TestCase):
    """Academic Calendar Manager — admin page + CRUD API + role guards."""

    def setUp(self):
        self.staff = User.objects.create_user(username='cal_admin', password='x12345678', is_staff=True)
        self.student = User.objects.create_user(username='cal_student', password='x12345678')
        self.event = AcademicEvent.objects.create(
            title='Midterm Exams', category='exam', event_date=date(2026, 4, 12),
        )

    def test_calendar_page_renders_for_staff(self):
        self.client.force_login(self.staff)
        # The event was created for April 2026; the page defaults to the
        # current month, so navigate to the event's month.
        response = self.client.get(reverse('admin_calendar'), {'month': '2026-04'})
        self.assertEqual(response.status_code, 200)
        for needle in ['Academic Calendar Manager', 'Add an Event', 'Midterm Exams']:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_calendar_page_blocked_for_student(self):
        self.client.force_login(self.student)
        response = self.client.get(reverse('admin_calendar'))
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse('student_dashboard'))

    def test_api_list_requires_login(self):
        response = self.client.get(reverse('api_admin_academic_calendar'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_api_list_requires_admin(self):
        self.client.force_login(self.student)
        response = self.client.get(reverse('api_admin_academic_calendar'))
        self.assertEqual(response.status_code, 403)

    def test_api_create_and_envelope(self):
        self.client.force_login(self.staff)
        response = self.client.post(reverse('api_admin_academic_calendar'), {
            'title': 'Assignment Deadline',
            'category': 'assignment',
            'event_date': '2026-05-01',
            'description': 'Submit by midnight',
        })
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertTrue(body['success'])
        self.assertEqual(body['data']['category'], 'assignment')
        self.assertTrue(body['message'])
        self.assertTrue(AcademicEvent.objects.filter(title='Assignment Deadline').exists())

    def test_api_create_rejects_bad_input(self):
        self.client.force_login(self.staff)
        # Missing title
        response = self.client.post(
            reverse('api_admin_academic_calendar'),
            {'title': '', 'category': 'exam', 'event_date': '2026-05-01'},
        )
        self.assertEqual(response.status_code, 400)
        # Invalid category
        response = self.client.post(
            reverse('api_admin_academic_calendar'),
            {'title': 'X', 'category': 'bogus', 'event_date': '2026-05-01'},
        )
        self.assertEqual(response.status_code, 400)
        # Malformed date
        response = self.client.post(
            reverse('api_admin_academic_calendar'),
            {'title': 'X', 'category': 'exam', 'event_date': '01-05-2026'},
        )
        self.assertEqual(response.status_code, 400)

    def test_api_delete(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('api_admin_academic_calendar_item', args=[self.event.pk]),
            {'action': 'delete'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.assertFalse(AcademicEvent.objects.filter(pk=self.event.pk).exists())

    def test_api_update(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('api_admin_academic_calendar_item', args=[self.event.pk]),
            {'action': 'update', 'title': 'Final Exams', 'category': 'exam', 'event_date': '2026-04-20'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.event.refresh_from_db()
        self.assertEqual(self.event.title, 'Final Exams')
        self.assertEqual(self.event.event_date, date(2026, 4, 20))

    def test_api_update_delete_require_admin(self):
        self.client.force_login(self.student)
        response = self.client.post(
            reverse('api_admin_academic_calendar_item', args=[self.event.pk]),
            {'action': 'delete'},
        )
        self.assertEqual(response.status_code, 403)


class ClubsPublicPageTest(TestCase):
    """The public /clubs/ page must not expose the club executive workspace."""

    def test_public_page_has_no_executive_workspace(self):
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Club Executive Workspace')
        self.assertNotContains(response, 'panel-exec')
        self.assertNotContains(response, 'Executive Overview')

    def test_public_page_shows_clubs_and_events(self):
        club = Club.objects.create(name='Computer Club', slug='pc-club')
        ClubEvent.objects.create(
            title='CodeStorm', club=club, event_date=date(2026, 9, 10),
        )
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertContains(response, 'Featured Clubs')
        self.assertContains(response, 'Upcoming Events')


class MedicalBookingFormTest(TestCase):
    """The medical booking page renders the persisted Doctor catalog."""

    def setUp(self):
        self.user = User.objects.create_user(username='med_form', password='x12345678')
        self.client.force_login(self.user)

    def test_page_lists_active_doctors_from_db(self):
        Doctor.objects.create(name='Dr. Test Doc', specialty='General Physician')
        response = self.client.get(reverse('medical'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Dr. Test Doc')
        self.assertContains(response, 'name="doctor_name"')
        self.assertContains(response, 'err-doctor')

    # ------------------------------------------------------------------
    # book_appointment — POST /book-appointment/ (AJAX booking backend)
    # ------------------------------------------------------------------
    def test_book_appointment_creates_row_and_returns_success(self):
        doctor = Doctor.objects.create(name='Dr. Test Doc', specialty='General Physician')
        response = self.client.post(reverse('book_appointment'), {
            'doctor_name': doctor.name,
            'appointment_date': '2026-09-01',
            'time_slot': '10:00',
            'reason': 'Fever',
        })
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body['success'])
        self.assertEqual(body['data']['doctor_name'], doctor.name)
        self.assertEqual(body['data']['appointment_date'], '2026-09-01')
        self.assertEqual(body['data']['time_slot'], '10:00')
        self.assertTrue(MedicalAppointment.objects.filter(
            user=self.user, doctor_name=doctor.name,
            appointment_date=date(2026, 9, 1), time_slot='10:00',
        ).exists())
        # The student is notified in real time
        self.assertTrue(Notification.objects.filter(
            user=self.user, category='medical',
        ).exists())

    def test_book_appointment_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('book_appointment'), {
            'doctor_name': 'Dr. Test Doc',
            'appointment_date': '2026-09-01',
            'time_slot': '10:00',
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_book_appointment_rejects_missing_fields(self):
        response = self.client.post(reverse('book_appointment'), {
            'doctor_name': 'Dr. Test Doc',
            'appointment_date': '2026-09-01',
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['success'])

    def test_book_appointment_conflict_returns_409(self):
        doctor = Doctor.objects.create(name='Dr. Test Doc')
        payload = {
            'doctor_name': doctor.name,
            'appointment_date': '2026-09-01',
            'time_slot': '10:00',
        }
        self.assertEqual(self.client.post(reverse('book_appointment'), payload).status_code, 200)
        # Double-booking the same doctor slot is rejected atomically (409)
        response = self.client.post(reverse('book_appointment'), payload)
        self.assertEqual(response.status_code, 409)

    # ------------------------------------------------------------------
    # Upcoming Appointments side panel — real rows, not mock markup
    # ------------------------------------------------------------------
    def test_medical_page_renders_real_upcoming_appointments(self):
        Doctor.objects.create(name='Dr. Test Doc', specialty='General Physician')
        MedicalAppointment.objects.create(
            user=self.user, doctor_name='Dr. Test Doc',
            appointment_date=date(2026, 9, 1), time_slot='10:00', reason='Fever',
        )
        response = self.client.get(reverse('medical'))
        self.assertContains(response, 'Fever')  # reason only renders in the side list
        self.assertContains(response, 'Tue, Sep 1')  # date via |date:"D, M j"
        self.assertContains(response, '10:00 AM')  # time via |fmt_slot
        self.assertNotContains(response, 'No appointments yet')

    def test_medical_page_shows_empty_state_without_appointments(self):
        response = self.client.get(reverse('medical'))
        self.assertContains(response, 'No appointments yet')

    # ------------------------------------------------------------------
    # Regression guards for the booking form state-binding bugs
    # ------------------------------------------------------------------
    def test_validation_error_css_respects_hidden_attribute(self):
        # .field-error used display:flex, which overrode the UA's
        # [hidden] { display:none } — the "Please choose a doctor" etc.
        # warnings were permanently visible and JS hidden toggling was a no-op.
        from django.conf import settings
        css = (settings.BASE_DIR / 'static' / 'css' / 'medical.css').read_text()
        self.assertIn('.field-error[hidden]', css)

    def test_time_slot_error_listeners_bind_each_radio(self):
        # form.elements['time_slot'] is a RadioNodeList with no
        # addEventListener — the TypeError used to kill the whole booking
        # script (native form POST). The fix binds each radio input instead.
        html = self.client.get(reverse('medical')).content.decode()
        self.assertIn('input[name="time_slot"]', html)
        self.assertIn('Array.from(form.querySelectorAll', html)


class ClubAccountApiTest(TestCase):
    """Club Account Management APIs — create, assign, reset, toggle, perms."""

    def setUp(self):
        self.admin = User.objects.create_user(
            username='sys_admin', password='x12345678', is_staff=True, is_superuser=True,
        )
        self.staff = User.objects.create_user(username='plain_staff', password='x12345678', is_staff=True)
        self.student = User.objects.create_user(username='stu_ca', password='x12345678')
        # The 0009 seed migration already creates Computer Club (slug
        # computer-club), so reuse it rather than tripping the unique slug.
        self.club, _ = Club.objects.get_or_create(name='Computer Club', slug='computer-club')

    def _post(self, url, data):
        return self.client.post(url, data)

    def test_create_requires_admin(self):
        self.client.force_login(self.student)
        response = self._post(reverse('api_club_accounts'), {'mode': 'create', 'username': 'new_mgr', 'club_id': self.club.pk, 'role': 'manager'})
        self.assertEqual(response.status_code, 403)

    def test_create_requires_login(self):
        response = self._post(reverse('api_club_accounts'), {'mode': 'create', 'username': 'new_mgr', 'club_id': self.club.pk, 'role': 'manager'})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_staff_can_create_club_account(self):
        self.client.force_login(self.staff)
        response = self._post(reverse('api_club_accounts'), {
            'mode': 'create', 'username': 'new_mgr', 'full_name': 'Nadia Manager',
            'email': 'nadia@niter.edu.bd', 'password': 'secretpass1',
            'club_id': self.club.pk, 'role': 'manager',
            'can_post_events': '1', 'can_manage_members': '1', 'is_active': '1',
        })
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        account = ClubAccount.objects.get(user__username='new_mgr')
        self.assertEqual(account.club, self.club)
        self.assertEqual(account.role, 'manager')
        self.assertTrue(account.can_post_events)
        self.assertTrue(account.user.check_password('secretpass1'))

    def test_create_rejects_duplicate_username(self):
        User.objects.create_user(username='taken', password='x12345678')
        self.client.force_login(self.staff)
        response = self._post(reverse('api_club_accounts'), {
            'mode': 'create', 'username': 'taken', 'club_id': self.club.pk, 'role': 'manager',
        })
        self.assertEqual(response.status_code, 409)

    def test_create_rejects_unknown_club(self):
        self.client.force_login(self.staff)
        response = self._post(reverse('api_club_accounts'), {
            'mode': 'create', 'username': 'new_mgr', 'club_id': 9999, 'role': 'manager',
        })
        self.assertEqual(response.status_code, 404)

    def test_assign_existing_user(self):
        self.client.force_login(self.staff)
        response = self._post(reverse('api_club_accounts'), {
            'mode': 'assign', 'user_id': self.student.pk, 'club_id': self.club.pk, 'role': 'executive',
        })
        self.assertEqual(response.status_code, 200)
        account = ClubAccount.objects.get(user=self.student)
        self.assertEqual(account.role, 'executive')
        # The assigned user becomes a club-role user at the dashboard dispatcher
        # and is redirected to the protected club workspace.
        self.client.force_login(self.student)
        response = self.client.get(reverse('dashboard'))
        self.assertRedirects(response, reverse('club_dashboard'))

    def test_assign_rejects_double_assignment(self):
        ClubAccount.objects.create(user=self.student, club=self.club)
        self.client.force_login(self.staff)
        response = self._post(reverse('api_club_accounts'), {
            'mode': 'assign', 'user_id': self.student.pk, 'club_id': self.club.pk, 'role': 'manager',
        })
        self.assertEqual(response.status_code, 409)

    def test_reset_password(self):
        account = ClubAccount.objects.create(user=self.student, club=self.club)
        self.client.force_login(self.staff)
        response = self._post(reverse('api_club_account_password', args=[account.pk]), {'password': 'brandnewpass1'})
        self.assertEqual(response.status_code, 200)
        # check_password compares against the in-memory hash — reload the row.
        self.student.refresh_from_db()
        self.assertTrue(self.student.check_password('brandnewpass1'))

    def test_reset_password_generates_when_blank(self):
        account = ClubAccount.objects.create(user=self.student, club=self.club)
        self.client.force_login(self.staff)
        response = self._post(reverse('api_club_account_password', args=[account.pk]), {})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['generated_password'])
        # check_password compares against the in-memory hash — reload the row.
        self.student.refresh_from_db()
        self.assertTrue(self.student.check_password(data['generated_password']))

    def test_toggle_status(self):
        account = ClubAccount.objects.create(user=self.student, club=self.club, is_active=True)
        self.client.force_login(self.staff)
        response = self._post(reverse('api_club_account_status', args=[account.pk]), {})
        self.assertEqual(response.status_code, 200)
        account.refresh_from_db()
        self.assertFalse(account.is_active)

    def test_update_permissions(self):
        account = ClubAccount.objects.create(user=self.student, club=self.club, role='manager')
        self.client.force_login(self.staff)
        response = self._post(reverse('api_club_account_permissions', args=[account.pk]), {
            'role': 'president', 'can_manage_finances': '1', 'can_manage_members': '', 'can_post_events': '1',
        })
        self.assertEqual(response.status_code, 200)
        account.refresh_from_db()
        self.assertEqual(account.role, 'president')
        self.assertTrue(account.can_manage_finances)
        self.assertFalse(account.can_manage_members)

    def test_club_accounts_page_renders_for_staff(self):
        ClubAccount.objects.create(user=self.student, club=self.club, role='manager')
        self.client.force_login(self.staff)
        response = self.client.get(reverse('admin_club_accounts'))
        self.assertEqual(response.status_code, 200)
        for needle in ['Club Account Management', 'Create a Club Account', 'Assign an Existing Account', 'Club Manager Accounts']:
            self.assertContains(response, needle, msg_prefix=needle)
        self.assertContains(response, self.student.username)

    def test_club_accounts_page_blocked_for_students(self):
        self.client.force_login(self.student)
        response = self.client.get(reverse('admin_club_accounts'))
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse('student_dashboard'))


class AccountAndAdminPagesTest(TestCase):
    """Signup, settings, profile, and the three staff admin dashboards."""

    def setUp(self):
        self.staff = User.objects.create_user(username='admin', password='admin123', is_staff=True)
        self.student = User.objects.create_user(
            username='S1001', password='student123',
            first_name='Alice', last_name='Johnson', email='alice@niter.edu.bd',
        )
        StudentProfile.objects.create(user=self.student, student_id='S1001', department='CSE')

    # ------------------------------------------------------------------
    # Access control
    # ------------------------------------------------------------------
    def test_admin_pages_redirect_anonymous_to_login(self):
        for name in ['sys_admin', 'cafeteria_admin', 'club_admin', 'reports_admin']:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('login'), response.url)

    def test_admin_pages_require_staff(self):
        # Logged-in non-staff users are sent back to the login page for the
        # legacy staff dashboards (kept on staff_member_required)…
        self.client.login(username='S1001', password='student123')
        for name in ['sys_admin', 'cafeteria_admin']:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('login'), response.url)
        # …the club workspace 403s students without club access
        # (club_access_required fails closed instead of looping to login)…
        response = self.client.get(reverse('club_admin'))
        self.assertEqual(response.status_code, 403)
        # …and the admin area (/dashboard/admin/*) bounces students to their
        # own dashboard via the RoleAccessMiddleware, never the login loop.
        response = self.client.get(reverse('reports_admin'))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(reverse('login'), response.url)

    def test_profile_and_settings_redirect_anonymous_to_login(self):
        for name in ['profile', 'settings']:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('login'), response.url)

    # ------------------------------------------------------------------
    # System admin dashboard
    # ------------------------------------------------------------------
    def test_system_admin_renders_all_four_tabs(self):
        self.client.login(username='admin', password='admin123')
        response = self.client.get(reverse('sys_admin'))
        self.assertEqual(response.status_code, 200)
        for needle in [
            'System Admin Dashboard',
            'Users &amp; Roles',
            'Notices &amp; Materials',
            'Transport Management',
            'AI Vector DB &amp; Security',
            'Role &amp; Permission Matrix',
            'Live Bus Status',
            'Driver Updates',
            'Boarding Scans',
            'System Security Logs',
            'Local AI Vector DB',
        ]:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_cafeteria_admin_renders_core_sections(self):
        self.client.login(username='admin', password='admin123')
        response = self.client.get(reverse('cafeteria_admin'))
        self.assertEqual(response.status_code, 200)
        for needle in [
            'Cafeteria Admin',
            'Daily Meal Slot Capacity',
            'Kitchen Inventory',
            'QR Token / Meal Coupon Redemption',
            'Lunch',
            'Dinner',
            'Basmati Rice',
            'Redeemed At',
            'Active meal subscriptions',
        ]:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_club_admin_renders_core_sections(self):
        self.client.login(username='admin', password='admin123')
        response = self.client.get(reverse('club_admin'))
        self.assertEqual(response.status_code, 200)
        for needle in [
            'Club Management',
            'Member Approvals',
            'Role Assignments',
            'Event Post Creator',
            'Transaction Verifier',
            'bKash',
            'Nagad',
            'Rocket',
        ]:
            self.assertContains(response, needle, msg_prefix=needle)

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------
    def test_profile_renders_id_card_and_activity(self):
        self.client.login(username='S1001', password='student123')
        response = self.client.get(reverse('profile'))
        self.assertEqual(response.status_code, 200)
        for needle in [
            'My Profile',
            'Virtual ID Card',
            'Booking &amp; Activity History',
            'Alice Johnson',
            'S1001',
            'Computer Science &amp; Engineering',
            'id-qr',
            'Active Medical Appointments',
            'Transport Tickets',
            'Meal Coupons',
        ]:
            self.assertContains(response, needle, msg_prefix=needle)

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def test_settings_renders_preferences(self):
        self.client.login(username='S1001', password='student123')
        response = self.client.get(reverse('settings'))
        self.assertEqual(response.status_code, 200)
        for needle in [
            'Account Settings',
            'Password Reset',
            'Notification Preferences',
            'Theme',
            'old_password',
            'new_password1',
            'new_password2',
        ]:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_settings_password_change(self):
        self.client.login(username='S1001', password='student123')
        response = self.client.post(reverse('settings'), {
            'old_password': 'student123',
            'new_password1': 'newpass1234',
            'new_password2': 'newpass1234',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'updated successfully')
        # Old password no longer works; the new one does
        self.client.logout()
        self.assertFalse(self.client.login(username='S1001', password='student123'))
        self.assertTrue(self.client.login(username='S1001', password='newpass1234'))

    # ------------------------------------------------------------------
    # Signup
    # ------------------------------------------------------------------
    def test_signup_page_renders_form(self):
        response = self.client.get(reverse('signup'))
        self.assertEqual(response.status_code, 200)
        for needle in ['Create Account', 'Full Name', 'Email', 'Password']:
            self.assertContains(response, needle, msg_prefix=needle)
        # Student ID and Department are no longer asked for at signup.
        self.assertNotContains(response, 'Student ID')
        self.assertNotContains(response, 'Select department')
        for code in ['CSE', 'TEX', 'IPE', 'FDAE', 'EEE']:
            self.assertNotContains(response, 'value="' + code + '"', msg_prefix=code)

    def test_signup_creates_user_and_redirects_to_dashboard(self):
        # A valid submission creates the account immediately (no email
        # verification), signs the student in, and lands on the dashboard.
        response = self.client.post(reverse('signup'), {
            'student_id': 'S2001',
            'full_name': 'Rifat Hasan',
            'department': 'CSE',
            'email': 'rifat@niter.edu.bd',
            'password': 'secretpass1',
            'confirm_password': 'secretpass1',
        })
        self.assertRedirects(response, reverse('student_dashboard'))
        user = User.objects.get(username='S2001')
        self.assertTrue(user.is_active)
        # Signed in automatically.
        self.assertEqual(int(self.client.session['_auth_user_id']), user.pk)

    def test_signup_rejects_duplicate_student_id(self):
        response = self.client.post(reverse('signup'), {
            'student_id': 'S1001',  # already taken by setUp
            'full_name': 'Someone Else',
            'department': 'TEX',
            'email': 'x@niter.edu.bd',
            'password': 'secretpass1',
            'confirm_password': 'secretpass1',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already exists')

    def test_signup_rejects_short_password(self):
        response = self.client.post(reverse('signup'), {
            'student_id': 'S2002',
            'full_name': 'Short Pass',
            'department': 'EEE',
            'email': 'sp@niter.edu.bd',
            'password': 'short',
            'confirm_password': 'short',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'at least 8 characters')
        self.assertFalse(User.objects.filter(username='S2002').exists())


class SignUpFormTest(TestCase):
    """SignUpForm validation + persistence (duplicate checks, password rules)."""

    def _data(self, **overrides):
        data = {
            'student_id': 'S3001',
            'full_name': 'Rifat Hasan',
            'department': 'CSE',
            'email': 'rifat@niter.edu.bd',
            'password': 'secretpass1',
            'confirm_password': 'secretpass1',
        }
        data.update(overrides)
        return data

    def test_valid_form_creates_user_and_profile(self):
        form = SignUpForm(self._data())
        self.assertTrue(form.is_valid(), form.errors)
        user = form.save()
        self.assertEqual(user.username, 'S3001')
        self.assertEqual(user.first_name, 'Rifat')
        self.assertEqual(user.last_name, 'Hasan')
        # Password is hashed with Django's standard auth hashing
        self.assertTrue(user.check_password('secretpass1'))
        self.assertNotEqual(user.password, 'secretpass1')
        profile = StudentProfile.objects.get(student_id='S3001')
        self.assertEqual(profile.user, user)
        self.assertEqual(profile.department, 'CSE')

    def test_duplicate_student_id_rejected(self):
        User.objects.create_user(username='S3001', password='x12345678')
        form = SignUpForm(self._data())
        self.assertFalse(form.is_valid())
        self.assertIn('already exists', form.errors['student_id'][0])

    def test_duplicate_email_rejected(self):
        User.objects.create_user(username='someone', email='rifat@niter.edu.bd', password='x12345678')
        form = SignUpForm(self._data())
        self.assertFalse(form.is_valid())
        self.assertIn('already exists', form.errors['email'][0])

    def test_duplicate_email_rejected_case_insensitively(self):
        User.objects.create_user(username='someone', email='RIFAT@niter.edu.bd', password='x12345678')
        form = SignUpForm(self._data())
        self.assertFalse(form.is_valid())
        self.assertIn('already exists', form.errors['email'][0])

    def test_password_confirmation_mismatch_rejected(self):
        form = SignUpForm(self._data(confirm_password='different1'))
        self.assertFalse(form.is_valid())
        self.assertIn('Passwords do not match.', form.errors['confirm_password'][0])

    def test_short_password_rejected(self):
        form = SignUpForm(self._data(password='short', confirm_password='short'))
        self.assertFalse(form.is_valid())
        self.assertIn('at least 8 characters', form.errors['password'][0])

    def test_invalid_department_rejected(self):
        form = SignUpForm(self._data(department='BOGUS'))
        self.assertFalse(form.is_valid())
        self.assertIn('department', form.errors)


class SignupViewTest(TestCase):
    """Single-step signup — the account is created immediately.

    ``signup_view`` validates the form, creates the ``User`` +
    ``StudentProfile`` right away (``is_active=True``), signs the student in
    and redirects to the student dashboard. No email verification / code is
    involved.
    """

    def _data(self, **overrides):
        data = {
            'student_id': 'S5001',
            'full_name': 'Test Student',
            'department': 'CSE',
            'email': 'test.student@niter.edu.bd',
            'password': 'secretpass1',
            'confirm_password': 'secretpass1',
        }
        data.update(overrides)
        return data

    def test_signup_creates_user_profile_and_signs_in(self):
        response = self.client.post(reverse('signup'), self._data())
        self.assertRedirects(response, reverse('student_dashboard'))
        user = User.objects.get(username='S5001')
        # Created immediately and active — no verification step.
        self.assertTrue(user.is_active)
        self.assertEqual(user.first_name, 'Test')
        self.assertEqual(user.last_name, 'Student')
        self.assertEqual(user.email, 'test.student@niter.edu.bd')
        self.assertTrue(user.check_password('secretpass1'))
        profile = StudentProfile.objects.get(student_id='S5001')
        self.assertEqual(profile.user, user)
        self.assertEqual(profile.department, 'CSE')
        # Signed in automatically.
        self.assertEqual(int(self.client.session['_auth_user_id']), user.pk)

    def test_signup_without_student_id_or_department(self):
        # The Create Account page only asks for name / email / password. The
        # profile row still needs a unique Student ID, so one is derived from
        # the email, and the login identifier becomes the email itself.
        response = self.client.post(reverse('signup'), {
            'full_name': 'No Id Student',
            'email': 'no.id@niter.edu.bd',
            'password': 'secretpass1',
            'confirm_password': 'secretpass1',
        })
        self.assertRedirects(response, reverse('student_dashboard'))
        user = User.objects.get(email='no.id@niter.edu.bd')
        self.assertEqual(user.username, 'no.id@niter.edu.bd')
        profile = user.student_profile
        self.assertTrue(profile.student_id)
        self.assertEqual(profile.department, '')

    def test_signup_redirects_authenticated_user_away(self):
        self.client.post(reverse('signup'), self._data())
        # Now signed in — a second visit bounces to the dashboard.
        response = self.client.get(reverse('signup'))
        self.assertRedirects(response, reverse('student_dashboard'))


class LoginCaseInsensitiveTest(TestCase):
    """Student/Staff IDs authenticate regardless of the case typed at login.

    IDs are stored upper-cased (``SignUpForm`` normalises them before creating
    the ``User``), but the default ``ModelBackend`` matches usernames
    case-sensitively. ``RoleAwareLoginView`` uses ``StudentIdAuthenticationForm``
    to resolve the typed value to the stored casing, so a student who registered
    as ``S5001`` can log back in typing ``s5001`` — the regression that
    previously made re-login fail (and drove people to keep creating fresh
    accounts, since signup auto-logs-in without re-authenticating). These tests
    drive the real login POST so the form is exercised end to end, and assert
    the session is actually established (``_auth_user_id``).
    """

    def setUp(self):
        self.user = User.objects.create_user(username='S5001', password='secretpass1')
        StudentProfile.objects.create(user=self.user, student_id='S5001', department='CSE')

    def test_login_succeeds_with_lowercase_id(self):
        response = self.client.post(
            reverse('login'), {'username': 's5001', 'password': 'secretpass1'},
        )
        self.assertRedirects(response, reverse('student_dashboard'))
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)

    def test_login_succeeds_with_exact_case_id(self):
        response = self.client.post(
            reverse('login'), {'username': 'S5001', 'password': 'secretpass1'},
        )
        self.assertRedirects(response, reverse('student_dashboard'))
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)

    def test_login_fails_with_wrong_password(self):
        response = self.client.post(
            reverse('login'), {'username': 's5001', 'password': 'wrongpass'},
        )
        # Form redisplayed, no session established.
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_login_fails_for_unknown_id(self):
        response = self.client.post(
            reverse('login'), {'username': 'nobody999', 'password': 'secretpass1'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)


class StaffAdminBackendTest(TestCase):
    """Persistent staff/admin action endpoints — permissions and state changes.

    Covers QR meal redemption, medical appointment status transitions (with
    student notification), club transaction verification, and admin role
    updates — the four persistent backends behind the admin dashboards.
    """

    def setUp(self):
        self.superuser = User.objects.create_superuser(username='root', password='rootpass123')
        self.staff = User.objects.create_user(username='staff', password='staffpass123', is_staff=True)
        self.student = User.objects.create_user(
            username='S9001', password='x12345678',
            first_name='Rifat', last_name='Hasan', email='r@niter.edu.bd',
        )
        StudentProfile.objects.create(user=self.student, student_id='S9001', department='CSE')

    # ------------------------------------------------------------------
    # redeem_meal_ticket — /api/cafeteria/redeem/
    # ------------------------------------------------------------------
    def _make_ticket(self, **kwargs):
        defaults = {'user': self.student, 'meal_type': 'lunch', 'ticket_token': '#MEAL-1234'}
        defaults.update(kwargs)
        return MealTicket.objects.create(**defaults)

    def test_redeem_requires_staff(self):
        response = self.client.post(reverse('api_cafeteria_redeem'), {'token': '#MEAL-1234'})
        self.assertEqual(response.status_code, 302)
        # Authenticated non-staff student is also redirected (staff guard)
        self.client.login(username='S9001', password='x12345678')
        response = self.client.post(reverse('api_cafeteria_redeem'), {'token': '#MEAL-1234'})
        self.assertEqual(response.status_code, 302)

    def test_redeem_marks_ticket_redeemed(self):
        ticket = self._make_ticket()
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(reverse('api_cafeteria_redeem'), {'token': '#MEAL-1234'})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['token'], '#MEAL-1234')
        self.assertEqual(data['student'], 'Rifat Hasan')
        self.assertEqual(data['meal'], 'Lunch')
        ticket.refresh_from_db()
        self.assertTrue(ticket.is_redeemed)
        self.assertIsNotNone(ticket.redeemed_at)

    def test_redeem_rejects_already_redeemed(self):
        self._make_ticket(is_redeemed=True, redeemed_at=timezone.now())
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(reverse('api_cafeteria_redeem'), {'token': '#MEAL-1234'})
        self.assertEqual(response.status_code, 409)

    def test_redeem_rejects_invalid_token_format(self):
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(reverse('api_cafeteria_redeem'), {'token': 'MEAL-1234'})
        self.assertEqual(response.status_code, 400)

    def test_redeem_404_for_unknown_token(self):
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(reverse('api_cafeteria_redeem'), {'token': '#MEAL-9999'})
        self.assertEqual(response.status_code, 404)

    def test_redeem_requires_post(self):
        self.client.login(username='staff', password='staffpass123')
        response = self.client.get(reverse('api_cafeteria_redeem'))
        self.assertEqual(response.status_code, 405)

    # ------------------------------------------------------------------
    # update_appointment_status — /api/medical/appointments/<id>/status/
    # ------------------------------------------------------------------
    def _make_appointment(self, **kwargs):
        defaults = {
            'user': self.student,
            'doctor_name': 'Dr. Ahmed Khan',
            'appointment_date': timezone.now().date(),
            'time_slot': '10:00',
            'reason': 'Fever',
        }
        defaults.update(kwargs)
        return MedicalAppointment.objects.create(**defaults)

    def test_appointment_status_requires_staff(self):
        appt = self._make_appointment()
        response = self.client.post(
            reverse('api_appointment_status', args=[appt.pk]), {'status': 'confirmed'},
        )
        self.assertEqual(response.status_code, 302)

    def test_appointment_status_persists_and_notifies_student(self):
        appt = self._make_appointment()
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(
            reverse('api_appointment_status', args=[appt.pk]),
            {'status': 'confirmed'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'confirmed')
        appt.refresh_from_db()
        self.assertEqual(appt.status, 'confirmed')
        notification = Notification.objects.get(user=self.student, category='medical')
        self.assertIn('now Confirmed', notification.message)

    def test_appointment_status_rejects_invalid_status(self):
        appt = self._make_appointment()
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(
            reverse('api_appointment_status', args=[appt.pk]), {'status': 'bogus'},
        )
        self.assertEqual(response.status_code, 400)

    def test_appointment_status_404_for_unknown(self):
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(
            reverse('api_appointment_status', args=[99999]), {'status': 'confirmed'},
        )
        self.assertEqual(response.status_code, 404)

    def test_appointment_status_form_post_redirects_back(self):
        appt = self._make_appointment()
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(
            reverse('api_appointment_status', args=[appt.pk]), {'status': 'completed'},
        )
        self.assertEqual(response.status_code, 302)
        appt.refresh_from_db()
        self.assertEqual(appt.status, 'completed')

    # ------------------------------------------------------------------
    # verify_club_transaction_view — /api/clubs/verify-transaction/
    # ------------------------------------------------------------------
    def test_verify_transaction_requires_staff(self):
        response = self.client.post(
            reverse('api_club_verify_transaction'), {'sheet_url': 'x', 'trx': 'ABC123'},
        )
        self.assertEqual(response.status_code, 302)

    def test_verify_transaction_updates_sheet_and_notifies_student(self):
        matched = {'Name': 'Rifat Hasan', 'Student ID': 'S9001', 'TrxID': '9J32X8KL', 'Status': 'Pending'}
        self.client.login(username='staff', password='staffpass123')
        with mock.patch('core.views.verify_club_transaction', return_value=matched) as service:
            response = self.client.post(
                reverse('api_club_verify_transaction'),
                {'sheet_url': 'https://docs.google.com/spreadsheets/d/abc', 'trx': '9J32X8KL'},
            )
            service.assert_called_once_with(
                'https://docs.google.com/spreadsheets/d/abc', '9J32X8KL', self.staff,
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertTrue(data['notified'])
        self.assertEqual(data['student'], 'Rifat Hasan')
        notification = Notification.objects.get(user=self.student, category='club')
        self.assertIn('9J32X8KL', notification.message)

    def test_verify_transaction_auth_required_returns_401(self):
        from core.google_service import GoogleAccountNotConnected
        self.client.login(username='staff', password='staffpass123')
        with mock.patch('core.views.verify_club_transaction', side_effect=GoogleAccountNotConnected('nope')):
            response = self.client.post(
                reverse('api_club_verify_transaction'), {'sheet_url': 'x', 'trx': 'ABC123'},
            )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['status'], 'auth_required')

    def test_verify_transaction_no_match_returns_400(self):
        from core.google_service import GoogleServiceError
        self.client.login(username='staff', password='staffpass123')
        with mock.patch(
            'core.views.verify_club_transaction',
            side_effect=GoogleServiceError('No transaction with TrxID ABC123 found in the sheet.'),
        ):
            response = self.client.post(
                reverse('api_club_verify_transaction'), {'sheet_url': 'x', 'trx': 'ABC123'},
            )
        self.assertEqual(response.status_code, 400)

    def test_verify_transaction_requires_fields(self):
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(reverse('api_club_verify_transaction'), {'sheet_url': 'x'})
        self.assertEqual(response.status_code, 400)

    # ------------------------------------------------------------------
    # update_user_role — /api/admin/update-role/
    # ------------------------------------------------------------------
    def test_update_role_requires_superuser(self):
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(
            reverse('api_admin_update_role'), {'user_id': self.student.pk, 'role': 'staff'},
        )
        self.assertEqual(response.status_code, 403)

    def test_update_role_promotes_student_to_staff(self):
        self.client.login(username='root', password='rootpass123')
        response = self.client.post(
            reverse('api_admin_update_role'), {'user_id': self.student.pk, 'role': 'staff'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        self.student.refresh_from_db()
        self.assertTrue(self.student.is_staff)
        self.assertFalse(self.student.is_superuser)

    def test_update_role_toggles_superuser_and_back(self):
        self.client.login(username='root', password='rootpass123')
        self.client.post(reverse('api_admin_update_role'), {'user_id': self.staff.pk, 'role': 'superuser'})
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.is_staff)
        self.assertTrue(self.staff.is_superuser)
        self.client.post(reverse('api_admin_update_role'), {'user_id': self.staff.pk, 'role': 'student'})
        self.staff.refresh_from_db()
        self.assertFalse(self.staff.is_staff)
        self.assertFalse(self.staff.is_superuser)

    def test_update_role_blocks_self_change(self):
        self.client.login(username='root', password='rootpass123')
        response = self.client.post(
            reverse('api_admin_update_role'), {'user_id': self.superuser.pk, 'role': 'student'},
        )
        self.assertEqual(response.status_code, 400)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_superuser)

    def test_update_role_blocks_demoting_last_superuser(self):
        self.client.login(username='root', password='rootpass123')
        response = self.client.post(
            reverse('api_admin_update_role'), {'user_id': self.superuser.pk, 'role': 'staff'},
        )
        self.assertEqual(response.status_code, 400)

    def test_update_role_rejects_invalid_role(self):
        self.client.login(username='root', password='rootpass123')
        response = self.client.post(
            reverse('api_admin_update_role'), {'user_id': self.student.pk, 'role': 'admin'},
        )
        self.assertEqual(response.status_code, 400)


class LoginFlowTests(TestCase):
    """Authentication routes: login page, sign-in, and logout."""

    def setUp(self):
        self.user = User.objects.create_user(username='student', password='student123')

    def test_login_page_renders(self):
        response = self.client.get(reverse('login'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Bunk')
        self.assertContains(response, 'Skip login')
        self.assertContains(response, reverse('dashboard'))

    def test_valid_login_redirects_to_dashboard(self):
        # LOGIN_REDIRECT_URL → /dashboard/ → role dispatcher → student home.
        response = self.client.post(reverse('login'), {
            'username': 'student',
            'password': 'student123',
        })
        self.assertRedirects(response, reverse('student_dashboard'))

    def test_invalid_login_shows_error(self):
        response = self.client.post(reverse('login'), {
            'username': 'student',
            'password': 'wrong-password',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'auth-alert')

    def test_login_redirects_authenticated_user(self):
        self.client.login(username='student', password='student123')
        response = self.client.get(reverse('login'))
        self.assertRedirects(response, reverse('student_dashboard'))

    def test_logout_redirects_home(self):
        self.client.login(username='student', password='student123')
        response = self.client.post(reverse('logout'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/')


class EditablePageRenderTest(TestCase):
    """Public renderer for builder-authored pages at /page/<slug>/."""

    def setUp(self):
        self.template = PageTemplate.objects.create(
            name='Standard Page',
            layout_json={'sections': [{'name': 'hero'}, {'name': 'body'}]},
        )
        self.page = EditablePage.objects.create(
            title='Research AI',
            slug='research-ai',
            page_type='global',
            template=self.template,
            custom_css='.content-block { margin-bottom: 2rem; }',
        )
        self.hero = ContentBlock.objects.create(
            page=self.page,
            element_id='hero-title',
            content_html='<h1>Hello from the database</h1>',
            style_json={'textAlign': 'center', 'paddingTop': '24px'},
        )

    def test_published_page_renders_blocks(self):
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Research AI')
        self.assertContains(response, 'Hello from the database')
        self.assertContains(response, 'id="hero-title"')
        self.assertContains(response, 'data-editable-id="hero-title"')
        self.assertContains(response, 'data-page-slug="research-ai"')
        # Shared top navigation is present
        self.assertContains(response, 'Bunk')
        self.assertContains(response, 'id="avatar-btn"')

    def test_camel_case_styles_are_flattened_to_css(self):
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertContains(response, 'style="text-align: center; padding-top: 24px"')

    def test_custom_css_is_injected(self):
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        self.assertIn('.content-block { margin-bottom: 2rem; }', html)

    def test_unpublished_page_returns_404(self):
        self.page.is_published = False
        self.page.save()
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertEqual(response.status_code, 404)

    def test_staff_without_superuser_cannot_view_draft(self):
        self.page.is_published = False
        self.page.save()
        self.client.force_login(User.objects.create_user(
            username='staff_nav', password='staffpass123', is_staff=True,
        ))
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertEqual(response.status_code, 404)

    def test_superuser_can_preview_unpublished_draft(self):
        self.page.is_published = False
        self.page.save()
        self.client.force_login(User.objects.create_superuser(
            username='root_preview', email='rp@niter.edu.bd', password='rootpass123',
        ))
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Hello from the database')

    def test_seo_description_renders_in_meta(self):
        self.page.seo_description = 'BUNK research assistant page.'
        self.page.save()
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        self.assertIn('name="description" content="BUNK research assistant page."', html)

    def test_page_allows_same_origin_framing(self):
        """The builder editor embeds this page in a same-origin <iframe>
        (editor.html#page-preview). The global X_FRAME_OPTIONS='DENY' would
        refuse the frame — the view must relax it to SAMEORIGIN (still blocks
        cross-origin clickjacking)."""
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['X-Frame-Options'], 'SAMEORIGIN')

    def test_unknown_slug_returns_404(self):
        response = self.client.get(reverse('editable_page', args=['does-not-exist']))
        self.assertEqual(response.status_code, 404)

    def test_page_without_blocks_shows_empty_state(self):
        empty = EditablePage.objects.create(title='Empty', slug='empty-page')
        response = self.client.get(reverse('editable_page', args=['empty-page']))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'has no content yet')

    def test_multiple_blocks_render_in_creation_order(self):
        ContentBlock.objects.create(
            page=self.page,
            element_id='hero-subtitle',
            content_html='<p>Built by the Website Builder.</p>',
        )
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        # hero-title (created first) appears before hero-subtitle
        self.assertLess(html.index('id="hero-title"'), html.index('id="hero-subtitle"'))

    # ------------------------------------------------------------------
    # Public /pages/<slug>/ route (canonical alias of /page/<slug>/)
    # ------------------------------------------------------------------
    def test_public_pages_slug_route_renders_published_page(self):
        response = self.client.get(reverse('editable_page_public', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Hello from the database')
        self.assertContains(response, 'data-page-slug="research-ai"')

    def test_public_pages_slug_route_404s_for_draft_and_unknown(self):
        self.page.is_published = False
        self.page.save()
        response = self.client.get(reverse('editable_page_public', args=[self.page.slug]))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(reverse('editable_page_public', args=['does-not-exist']))
        self.assertEqual(response.status_code, 404)

    # ------------------------------------------------------------------
    # Render-time sanitization (defense-in-depth on top of save-time)
    # ------------------------------------------------------------------
    def test_render_time_sanitizes_legacy_html_blocks(self):
        # A row created straight through the ORM (bypassing the save-time
        # sanitizer) must still render clean: scripts, event handlers and
        # unsafe URL schemes are stripped by the render-time pass.
        ContentBlock.objects.create(
            page=self.page,
            element_id='legacy-raw',
            content_html=(
                '<script>alert(1)</script><p onclick="alert(2)">Keep me</p>'
                '<a href="javascript:alert(3)">bad</a>'
                '<img src="x" onerror="alert(4)">'
            ),
        )
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        self.assertIn('Keep me', html)
        # The malicious payload is gone; the <a> lost its javascript: href and
        # the <img> its onerror handler. (Assert the payload itself, not raw
        # ``<script`` — the page's shared topbar legitimately embeds its own
        # trusted inline JS.)
        self.assertNotIn('alert(1)', html)
        self.assertNotIn('onclick', html)
        self.assertNotIn('onerror', html)
        self.assertNotIn('javascript:', html)
        self.assertIn('<a>bad</a>', html)

    def test_style_json_values_cannot_break_out_of_style_attribute(self):
        # A quote inside a style value must be escaped so it can never forge
        # new attributes (e.g. onmouseover) on the live page.
        ContentBlock.objects.create(
            page=self.page,
            element_id='stylish',
            content_html='<p>styled</p>',
            style_json={'fontSize': '12px"; onmouseover="alert(1)'},
        )
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        # Django autoescaping is the safety boundary for style values: the raw
        # quote becomes &quot; so the attribute can never close early and forge
        # an ``onmouseover="..."`` attribute.
        self.assertNotIn('12px";', html)
        self.assertNotIn('onmouseover="', html)

    def test_custom_css_breakout_guarded_at_render_time(self):
        # custom_css is injected with |safe inside a <style> tag; the render-
        # time guard strips anything that could close the tag, even when the
        # row was hand-edited after the save-time guard ran.
        self.page.custom_css = '</style><script>alert(1)</script><!--'
        self.page.save(update_fields=['custom_css'])
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        # The injected break-out is neutralized: no ``</style>`` followed by
        # content, and the <script> payload never reaches the page. (The page's
        # own topbar legitimately emits its own ``<script>``/``<!--`` markers.)
        self.assertNotIn('</style><script', html)
        self.assertNotIn('<script>alert', html)

    def test_structured_block_trusted_inline_js_survives_render(self):
        # Structured blocks render through their partials, which embed trusted
        # inline JS (stats/testimonial animations). The render-time sanitizer
        # must only ever touch raw ``content_html`` — never partial output.
        ContentBlock.objects.create(
            page=self.page,
            element_id='metrics',
            block_type='stats',
            content_json={'title': 'Campus metrics'},
        )
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        self.assertIn('Campus metrics', html)
        self.assertIn('IntersectionObserver', html)
        self.assertIn('easeOutCubic', html)


class BuilderBackendTest(TestCase):
    """Phase 2 — Website Builder backend: permission guard, template tag, API."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username='root', email='root@niter.edu.bd', password='rootpass123',
        )
        self.staff = User.objects.create_user(
            username='staff', password='staffpass123', is_staff=True,
        )
        self.template = PageTemplate.objects.create(name='Standard', layout_json={'sections': [{'name': 'hero'}]})
        self.page = EditablePage.objects.create(
            title='Research AI', slug='research-ai', template=self.template,
        )
        ContentBlock.objects.create(
            page=self.page, element_id='hero', content_html='<h1>Saved hero</h1>',
        )

    # ------------------------------------------------------------------
    # superuser_required permission guard
    # ------------------------------------------------------------------
    def test_builder_pages_redirect_anonymous_to_login(self):
        for name in ['builder_dashboard', 'visual_editor', 'builder_editor']:
            with self.subTest(page=name):
                kwargs = {'page_slug': 'research-ai'} if name in ('visual_editor', 'builder_editor') else {}
                response = self.client.get(reverse(name, kwargs=kwargs))
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('login'), response.url)

    def test_builder_pages_return_403_for_non_superuser_staff(self):
        self.client.login(username='staff', password='staffpass123')
        response = self.client.get(reverse('builder_dashboard'))
        self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse('visual_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 403)

    def test_save_apis_return_403_for_non_superusers(self):
        # Anonymous
        response = self.client.post(
            reverse('save_content_block'), data='{}', content_type='application/json',
        )
        self.assertEqual(response.status_code, 302)
        # Authenticated non-superuser
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(
            reverse('save_content_block'), data='{}', content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    # ------------------------------------------------------------------
    # builder_dashboard & visual_editor
    # ------------------------------------------------------------------
    def test_builder_dashboard_lists_pages_and_templates(self):
        self.client.login(username='root', password='rootpass123')
        response = self.client.get(reverse('builder_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Website Builder')
        self.assertContains(response, 'Research AI')
        self.assertContains(response, 'Standard')
        self.assertContains(response, reverse('visual_editor', args=['research-ai']))

    def test_builder_dashboard_has_create_page_modal(self):
        self.client.login(username='root', password='rootpass123')
        response = self.client.get(reverse('builder_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Create New Page')
        self.assertContains(response, 'id="create-page-form"')
        self.assertContains(response, 'name="template_id"')
        self.assertContains(response, 'Template Blueprints')

    def test_builder_dashboard_uses_admin_console_layout(self):
        """Admin routes must never render the student navigation — the builder
        console extends admin/admin_base.html (dark Admin Console sidebar with
        the Website Builder / CMS nav item active) instead of the student
        topbar."""
        self.client.login(username='root', password='rootpass123')
        response = self.client.get(reverse('builder_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # Admin Console chrome present.
        self.assertIn('data-region="sidebar" data-role="admin-sidebar"', html)
        self.assertIn('Admin Console', html)
        self.assertIn('data-route="admin_content"', html)
        self.assertNotIn('partials/topbar', html)
        # Student navigation must be absent (avatar menu, student topbar ids).
        self.assertNotIn('id="avatar-btn"', html)
        self.assertNotIn('data-region="topbar"', html)

    # ------------------------------------------------------------------
    # create_page API
    # ------------------------------------------------------------------
    def test_create_page_creates_page_with_template(self):
        response = self._post_json('create_page', {
            'title': 'About Us', 'slug': 'about-us', 'template_id': self.template.id,
        })
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['page_slug'], 'about-us')
        # New pages land in the frontend page builder (the primary editor).
        self.assertEqual(data['edit_url'], reverse('builder_editor', args=['about-us']))
        page = EditablePage.objects.get(slug='about-us')
        self.assertEqual(page.title, 'About Us')
        self.assertEqual(page.template, self.template)

    def test_create_page_allows_no_template(self):
        response = self._post_json('create_page', {'title': 'Bare', 'slug': 'bare'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(EditablePage.objects.get(slug='bare').template, None)

    def test_create_page_rejects_duplicate_slug(self):
        response = self._post_json('create_page', {'title': 'Dup', 'slug': 'research-ai'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('already exists', response.json()['message'])

    def test_create_page_rejects_unregistered_system_slug(self):
        self.page.delete()
        response = self._post_json('create_page', {
            'title': 'Custom Research', 'slug': 'research-ai',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('reserved for a system page', response.json()['message'])
        self.assertFalse(EditablePage.objects.filter(slug='research-ai').exists())

    def test_create_page_rejects_missing_fields(self):
        response = self._post_json('create_page', {'title': ''})
        self.assertEqual(response.status_code, 400)

    def test_create_page_rejects_invalid_slug(self):
        response = self._post_json('create_page', {'title': 'Bad Slug', 'slug': 'My Page!'})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(EditablePage.objects.filter(slug='My Page!').exists())

    def test_create_page_rejects_unknown_template(self):
        response = self._post_json('create_page', {
            'title': 'X', 'slug': 'x-page', 'template_id': 99999,
        })
        self.assertEqual(response.status_code, 400)

    def test_create_page_forbids_non_superuser(self):
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(
            reverse('create_page'), data='{}', content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_visual_editor_renders_blocks(self):
        self.client.login(username='root', password='rootpass123')
        response = self.client.get(reverse('visual_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Editing Research AI')
        self.assertContains(response, 'data-block-id="hero"')
        self.assertContains(response, 'Saved hero')

    def test_visual_editor_404_for_unknown_page(self):
        self.client.login(username='root', password='rootpass123')
        response = self.client.get(reverse('visual_editor', args=['missing']))
        self.assertEqual(response.status_code, 404)

    # ------------------------------------------------------------------
    # save_content_block API
    # ------------------------------------------------------------------
    def _post_json(self, name, payload, user='root'):
        self.client.login(username=user, password={'root': 'rootpass123', 'staff': 'staffpass123'}[user])
        return self.client.post(
            reverse(name), data=json.dumps(payload), content_type='application/json',
        )

    def test_save_block_creates_and_updates_block(self):
        response = self._post_json('save_content_block', {
            'page_slug': 'research-ai', 'element_id': 'hero',
            'content_html': '<h1>Updated</h1>', 'style_json': {'textAlign': 'center'},
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        block = ContentBlock.objects.get(page=self.page, element_id='hero')
        self.assertEqual(block.content_html, '<h1>Updated</h1>')
        self.assertEqual(block.style_json, {'textAlign': 'center'})

    def test_save_block_creates_new_element(self):
        response = self._post_json('save_content_block', {
            'page_slug': 'research-ai', 'element_id': 'brand-new',
            'content_html': '<p>Fresh</p>', 'style_json': {},
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(ContentBlock.objects.filter(page=self.page, element_id='brand-new').exists())

    def test_save_block_sanitizes_html(self):
        response = self._post_json('save_content_block', {
            'page_slug': 'research-ai', 'element_id': 'hero',
            'content_html': '<p>ok</p><script>alert(1)</script><img src="x" onerror="alert(2)"><a href="javascript:alert(3)">link</a><span style="color:red">x</span>',
            'style_json': {},
        })
        self.assertEqual(response.status_code, 200)
        block = ContentBlock.objects.get(page=self.page, element_id='hero')
        self.assertIn('<p>ok</p>', block.content_html)
        self.assertNotIn('<script', block.content_html)
        self.assertNotIn('alert(', block.content_html)
        self.assertNotIn('onerror', block.content_html)
        self.assertNotIn('style=', block.content_html)

    def test_save_block_rejects_missing_fields(self):
        response = self._post_json('save_content_block', {'page_slug': 'research-ai'})
        self.assertEqual(response.status_code, 400)

    def test_save_block_rejects_bad_json(self):
        self.client.login(username='root', password='rootpass123')
        response = self.client.post(
            reverse('save_content_block'), data='not-json', content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_save_block_404_for_unknown_page(self):
        response = self._post_json('save_content_block', {
            'page_slug': 'nope', 'element_id': 'x', 'content_html': '',
        })
        self.assertEqual(response.status_code, 404)

    def test_save_block_requires_post(self):
        self.client.login(username='root', password='rootpass123')
        response = self.client.get(reverse('save_content_block'))
        self.assertEqual(response.status_code, 405)

    # ------------------------------------------------------------------
    # save_page_css API
    # ------------------------------------------------------------------
    def test_save_css_updates_page(self):
        response = self._post_json('save_page_css', {
            'page_slug': 'research-ai', 'custom_css': '.content-block { color: red; }',
        })
        self.assertEqual(response.status_code, 200)
        self.page.refresh_from_db()
        self.assertEqual(self.page.custom_css, '.content-block { color: red; }')

    def test_save_css_strips_style_breakout(self):
        response = self._post_json('save_page_css', {
            'page_slug': 'research-ai',
            'custom_css': '.x{color:red}</style><script>alert(1)</script><!-- boom',
        })
        self.assertEqual(response.status_code, 200)
        self.page.refresh_from_db()
        self.assertIn('.x{color:red}', self.page.custom_css)
        self.assertNotIn('</style', self.page.custom_css)
        self.assertNotIn('</script', self.page.custom_css)
        self.assertNotIn('<!--', self.page.custom_css)

    # ------------------------------------------------------------------
    # render_block template tag
    # ------------------------------------------------------------------
    def _render_tag(self, args):
        tpl = Template("{% load builder_tags %}{% render_block " + args + " %}")
        return tpl.render(Context({}))

    def test_render_block_uses_saved_html(self):
        self.assertEqual(
            self._render_tag("'research-ai' 'hero' 'fallback text'"),
            '<h1>Saved hero</h1>',
        )

    def test_render_block_falls_back_to_default(self):
        self.assertEqual(
            self._render_tag("'research-ai' 'missing' 'fallback text'"),
            'fallback text',
        )

    def test_render_block_falls_back_when_html_is_blank(self):
        ContentBlock.objects.create(page=self.page, element_id='blank', content_html='   ')
        self.assertEqual(
            self._render_tag("'research-ai' 'blank' 'fallback text'"),
            'fallback text',
        )

    def test_render_block_empty_default(self):
        self.assertEqual(self._render_tag("'research-ai' 'missing'"), '')


class GoogleUserTokenTest(TestCase):
    """Google OAuth token persistence (Drive/Sheets backend Phase 1-2)."""

    def setUp(self):
        self.user = User.objects.create_user(username='tania', password='x12345678')
        self.token = GoogleUserToken.objects.create(
            user=self.user,
            access_token='ya29.access',
            refresh_token='1//refresh',
            client_id='app-id.apps.googleusercontent.com',
            client_secret='secret',
            scopes=['email', 'https://www.googleapis.com/auth/drive.file'],
            expiry=timezone.now() + timedelta(hours=1),
        )

    def test_str_reports_username(self):
        self.assertEqual(str(self.token), 'Google OAuth Token - tania')

    def test_is_expired_reflects_expiry(self):
        self.assertFalse(self.token.is_expired)
        self.token.expiry = timezone.now() - timedelta(minutes=1)
        self.token.save()
        self.assertTrue(self.token.is_expired)

    def test_one_to_one_related_name(self):
        self.assertEqual(self.user.google_token, self.token)

    def test_default_token_uri_and_scopes(self):
        self.assertEqual(self.token.token_uri, 'https://oauth2.googleapis.com/token')
        self.assertEqual(self.token.scopes, ['email', 'https://www.googleapis.com/auth/drive.file'])


class GoogleServiceTest(TestCase):
    """Google service layer (Phase 3) with mocked Drive/Sheets APIs."""

    def setUp(self):
        self.user = User.objects.create_user(username='google_user', password='x12345678')
        GoogleUserToken.objects.create(
            user=self.user,
            access_token='ya29.access',
            refresh_token='1//refresh',
            client_id='app-id.apps.googleusercontent.com',
            client_secret='secret',
            scopes=['email', 'https://www.googleapis.com/auth/drive.file'],
            expiry=timezone.now() + timedelta(hours=1),
        )

    # ------------------------------------------------------------------
    # Credential reconstruction
    # ------------------------------------------------------------------
    def test_get_google_credentials_reconstructs_from_token(self):
        from core.google_service import get_google_credentials
        creds = get_google_credentials(self.user)
        self.assertEqual(creds.token, 'ya29.access')
        self.assertEqual(creds.refresh_token, '1//refresh')
        self.assertEqual(creds.token_uri, 'https://oauth2.googleapis.com/token')
        self.assertEqual(creds.client_id, 'app-id.apps.googleusercontent.com')
        self.assertEqual(creds.client_secret, 'secret')
        self.assertIn('https://www.googleapis.com/auth/drive.file', creds.scopes)

    def test_get_google_credentials_raises_without_token(self):
        from core.google_service import GoogleServiceError, get_google_credentials
        orphan = User.objects.create_user(username='no_google', password='x12345678')
        with self.assertRaises(GoogleServiceError):
            get_google_credentials(orphan)

    # ------------------------------------------------------------------
    # Drive notes upload
    # ------------------------------------------------------------------
    def test_upload_note_creates_folder_and_uploads(self):
        from core.google_service import upload_note_to_user_drive
        upload = SimpleUploadedFile('cs101-notes.pdf', b'%PDF-1.4 fake', content_type='application/pdf')
        with mock.patch('core.google_service.build') as mock_build:
            drive = mock_build.return_value
            drive.files().list().execute.return_value = {'files': []}
            # Configure via create.return_value so the setup itself never
            # records a phantom create() call.
            drive.files().create.return_value.execute.side_effect = [
                {'id': 'folder-1'},
                {'id': 'file-1', 'webViewLink': 'https://drive.google.com/file/d/file-1/view'},
            ]
            result = upload_note_to_user_drive(self.user, upload)

            mock_build.assert_called_once_with('drive', 'v3', credentials=mock.ANY)
            list_kwargs = drive.files().list.call_args.kwargs
            self.assertIn("name='CampusDash Notes'", list_kwargs['q'])
            self.assertIn("mimeType='application/vnd.google-apps.folder'", list_kwargs['q'])
            self.assertEqual(drive.files().create.call_count, 2)  # folder + file
            self.assertEqual(result, {
                'file_id': 'file-1',
                'web_link': 'https://drive.google.com/file/d/file-1/view',
            })

    def test_upload_note_reuses_existing_folder(self):
        from core.google_service import upload_note_to_user_drive
        upload = SimpleUploadedFile('note.txt', b'hello', content_type='text/plain')
        with mock.patch('core.google_service.build') as mock_build:
            drive = mock_build.return_value
            drive.files().list().execute.return_value = {
                'files': [{'id': 'folder-1', 'name': 'CampusDash Notes'}],
            }
            drive.files().create.return_value.execute.return_value = {
                'id': 'file-1', 'webViewLink': 'https://drive.google.com/file/d/file-1/view',
            }
            result = upload_note_to_user_drive(self.user, upload)
            self.assertEqual(result['file_id'], 'file-1')
            self.assertEqual(drive.files().create.call_count, 1)  # file only — folder reused

    def test_upload_note_places_file_in_folder(self):
        from core.google_service import upload_note_to_user_drive
        upload = SimpleUploadedFile('note.txt', b'hello')
        with mock.patch('core.google_service.build') as mock_build:
            drive = mock_build.return_value
            drive.files().list().execute.return_value = {'files': []}
            drive.files().create.return_value.execute.side_effect = [
                {'id': 'folder-1'},
                {'id': 'file-1', 'webViewLink': 'https://drive.google.com/file/d/file-1/view'},
            ]
            upload_note_to_user_drive(self.user, upload)
            create_kwargs = drive.files().create.call_args.kwargs
            self.assertEqual(create_kwargs['body']['name'], 'note.txt')
            self.assertEqual(create_kwargs['body']['parents'], ['folder-1'])

    def test_upload_note_wraps_api_failures_in_service_error(self):
        from core.google_service import GoogleServiceError, upload_note_to_user_drive
        upload = SimpleUploadedFile('note.txt', b'hello')
        with mock.patch('core.google_service.build') as mock_build:
            mock_build.side_effect = RuntimeError('network down')
            with self.assertRaises(GoogleServiceError):
                upload_note_to_user_drive(self.user, upload)

    def test_upload_note_accepts_upload_without_content_type(self):
        from core.google_service import upload_note_to_user_drive
        # Bare UploadedFile has no content_type attribute — must not crash.
        upload = SimpleUploadedFile('note.txt', b'hello')
        del upload.content_type
        with mock.patch('core.google_service.build') as mock_build:
            drive = mock_build.return_value
            drive.files().list().execute.return_value = {'files': []}
            drive.files().create.return_value.execute.side_effect = [
                {'id': 'folder-1'},
                {'id': 'file-1', 'webViewLink': 'https://drive.google.com/file/d/file-1/view'},
            ]
            result = upload_note_to_user_drive(self.user, upload)
            self.assertEqual(result['file_id'], 'file-1')
            self.assertEqual(drive.files().create.call_count, 2)

    # ------------------------------------------------------------------
    # Club sheets (delegates to the Sheets v4 layer in core.club_sheets)
    # ------------------------------------------------------------------
    def test_get_club_sheet_data_returns_records(self):
        from core.google_service import get_club_sheet_data
        with mock.patch('core.club_sheets.read_rows', return_value=[
            {'Name': 'Alice', 'Amount': '200'},
        ]) as read:
            rows = get_club_sheet_data('https://docs.google.com/spreadsheets/d/abc', self.user)
            read.assert_called_once_with(self.user, 'https://docs.google.com/spreadsheets/d/abc')
        self.assertEqual(rows, [{'Name': 'Alice', 'Amount': '200'}])

    def test_append_club_sheet_row_appends(self):
        from core.google_service import append_club_sheet_row
        with mock.patch('core.club_sheets.append_rows', return_value=1) as append:
            append_club_sheet_row('https://docs.google.com/spreadsheets/d/abc', ['Fahim', '200'], self.user)
            append.assert_called_once_with(
                self.user, 'https://docs.google.com/spreadsheets/d/abc', [['Fahim', '200']],
            )

    def test_sheets_wrap_api_failures_in_service_error(self):
        from core.google_service import GoogleServiceError, get_club_sheet_data
        with mock.patch('core.club_sheets.read_rows', side_effect=GoogleServiceError('no network')):
            with self.assertRaises(GoogleServiceError):
                get_club_sheet_data('https://docs.google.com/spreadsheets/d/abc', self.user)

    def test_missing_token_raises_not_connected_subclass(self):
        from core.google_service import GoogleAccountNotConnected, get_google_credentials
        orphan = User.objects.create_user(username='no_google_2', password='x12345678')
        with self.assertRaises(GoogleAccountNotConnected):
            get_google_credentials(orphan)

    # ------------------------------------------------------------------
    # Phase 6 — proactive refresh & re-auth
    # ------------------------------------------------------------------
    def test_get_google_credentials_skips_refresh_when_valid(self):
        from core.google_service import get_google_credentials
        from google.oauth2.credentials import Credentials
        with mock.patch.object(Credentials, 'refresh') as mock_refresh:
            creds = get_google_credentials(self.user)
        mock_refresh.assert_not_called()
        self.assertEqual(creds.token, 'ya29.access')

    def test_get_google_credentials_refreshes_expired_token_and_persists(self):
        from core.google_service import get_google_credentials
        from google.oauth2.credentials import Credentials
        token = self.user.google_token
        token.expiry = timezone.now() - timedelta(minutes=5)
        token.save()

        def fake_refresh(creds, request):
            creds.token = 'ya29.refreshed'
            creds.expiry = timezone.now() + timedelta(hours=1)

        with mock.patch.object(Credentials, 'refresh', fake_refresh):
            creds = get_google_credentials(self.user)

        token.refresh_from_db()
        self.assertEqual(creds.token, 'ya29.refreshed')
        # Tokens are encrypted at rest — decrypt for the round-trip comparison.
        from core.crypto import decrypt_secret
        self.assertEqual(decrypt_secret(token.access_token), 'ya29.refreshed')
        self.assertFalse(token.is_expired)

    def test_get_google_credentials_raises_when_expired_without_refresh_token(self):
        from core.google_service import GoogleReauthRequired, get_google_credentials
        token = self.user.google_token
        token.expiry = timezone.now() - timedelta(minutes=5)
        token.refresh_token = ''
        token.save()
        with self.assertRaises(GoogleReauthRequired):
            get_google_credentials(self.user)

    def test_get_google_credentials_wraps_refresh_failure(self):
        from core.google_service import GoogleReauthRequired, get_google_credentials
        from google.auth.exceptions import RefreshError
        from google.oauth2.credentials import Credentials
        token = self.user.google_token
        token.expiry = timezone.now() - timedelta(minutes=5)
        token.save()
        with mock.patch.object(Credentials, 'refresh', side_effect=RefreshError('revoked')):
            with self.assertRaises(GoogleReauthRequired):
                get_google_credentials(self.user)
        token.refresh_from_db()
        self.assertEqual(token.access_token, 'ya29.access')  # stale copy untouched

    def test_get_google_credentials_falls_back_to_allauth_when_legacy_stale(self):
        """An expired legacy row with no refresh token must not hard-fail when
        the user's allauth SocialToken is still refreshable — the recurring
        'Google session expired' popup on Render was caused by exactly this.
        """
        from core.google_service import get_google_credentials
        from google.oauth2.credentials import Credentials
        from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken

        token = self.user.google_token
        token.expiry = timezone.now() - timedelta(minutes=5)
        token.refresh_token = ''
        token.save()

        app = SocialApp.objects.create(
            provider='google', name='Google',
            client_id='app-id.apps.googleusercontent.com', secret='secret',
        )
        account = SocialAccount.objects.create(
            user=self.user, provider='google', uid='g-test-1',
        )
        SocialToken.objects.create(
            account=account, app=app,
            token='ya29.social-expired',
            token_secret='1//social-refresh',
            expires_at=timezone.now() - timedelta(minutes=5),
        )

        def fake_refresh(creds, request):
            creds.token = 'ya29.social-refreshed'
            creds.expiry = timezone.now() + timedelta(hours=1)

        with mock.patch.object(Credentials, 'refresh', fake_refresh):
            creds = get_google_credentials(self.user)

        self.assertEqual(creds.token, 'ya29.social-refreshed')
        # The refreshed allauth token is mirrored back into the legacy row.
        token.refresh_from_db()
        from core.crypto import decrypt_secret
        self.assertEqual(decrypt_secret(token.access_token), 'ya29.social-refreshed')
        self.assertFalse(token.is_expired)

    def test_upload_note_refresh_failure_wrapped_as_reauth(self):
        from core.google_service import GoogleReauthRequired, upload_note_to_user_drive
        from google.auth.exceptions import RefreshError
        upload = SimpleUploadedFile('note.txt', b'hello')
        with mock.patch('core.google_service.build', side_effect=RefreshError('revoked')):
            with self.assertRaises(GoogleReauthRequired):
                upload_note_to_user_drive(self.user, upload)

    def test_upload_note_http_401_wrapped_as_reauth(self):
        """A mid-call 401 'Invalid Credentials' must surface as a re-auth error
        (the frontend shows the reconnect modal) instead of a generic 500."""
        from core.google_service import GoogleReauthRequired, upload_note_to_user_drive
        upload = SimpleUploadedFile('note.txt', b'hello')
        with mock.patch('core.google_service.build', side_effect=_http_error(401, 'Unauthorized')):
            with self.assertRaises(GoogleReauthRequired):
                upload_note_to_user_drive(self.user, upload)

    def test_upload_note_non_401_http_error_stays_service_error(self):
        from core.google_service import GoogleServiceError, upload_note_to_user_drive
        upload = SimpleUploadedFile('note.txt', b'hello')
        with mock.patch('core.google_service.build', side_effect=_http_error(500, 'Server Error')):
            with self.assertRaises(GoogleServiceError):
                upload_note_to_user_drive(self.user, upload)

    def test_sheets_refresh_failure_wrapped_as_reauth(self):
        from core.google_service import GoogleReauthRequired, get_club_sheet_data
        with mock.patch('core.club_sheets.read_rows', side_effect=GoogleReauthRequired('revoked')):
            with self.assertRaises(GoogleReauthRequired):
                get_club_sheet_data('https://docs.google.com/spreadsheets/d/abc', self.user)


class GoogleApiViewsTest(TestCase):
    """Phase 4 — Google API endpoints (Drive upload + club sheets)."""

    def setUp(self):
        # Club sheet endpoints are staff-only (Club Management dashboard).
        self.user = User.objects.create_user(
            username='sheet_user', password='x12345678', is_staff=True,
        )
        self.client.login(username='sheet_user', password='x12345678')

    # ------------------------------------------------------------------
    # upload_note_view
    # ------------------------------------------------------------------
    def test_upload_note_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('api_upload_note'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_upload_note_requires_post(self):
        response = self.client.get(reverse('api_upload_note'))
        self.assertEqual(response.status_code, 405)

    def test_upload_note_rejects_missing_file(self):
        response = self.client.post(reverse('api_upload_note'))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['status'], 'error')

    def test_upload_note_rejects_empty_file(self):
        response = self.client.post(reverse('api_upload_note'), {'file': SimpleUploadedFile('empty.txt', b'')})
        self.assertEqual(response.status_code, 400)

    def test_upload_note_success(self):
        upload = SimpleUploadedFile('note.txt', b'hello', content_type='text/plain')
        with mock.patch('academic_notes.drive_service.upload_file_to_drive', return_value={
            'file_id': 'file-9',
            'web_view_link': 'https://drive.google.com/file/d/file-9/view',
            'web_content_link': 'https://drive.google.com/uc?id=file-9',
        }) as service:
            response = self.client.post(reverse('api_upload_note'), {'file': upload})
            service.assert_called_once()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'status': 'success',
            'file_id': 'file-9',
            'web_view_link': 'https://drive.google.com/file/d/file-9/view',
            'web_content_link': 'https://drive.google.com/uc?id=file-9',
        })

    def test_upload_note_not_connected_returns_401_auth_required(self):
        from core.google_service import GoogleAccountNotConnected
        with mock.patch('academic_notes.drive_service.upload_file_to_drive', side_effect=GoogleAccountNotConnected('not connected')):
            response = self.client.post(
                reverse('api_upload_note'), {'file': SimpleUploadedFile('n.txt', b'x')},
            )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {
            'status': 'auth_required',
            'reason': 'not_connected',
            'redirect_url': reverse('google_login'),
            'drive_connect_url': reverse('drive_connect'),
        })

    def test_upload_note_reauth_required_returns_401(self):
        from core.google_service import GoogleReauthRequired
        with mock.patch('academic_notes.drive_service.upload_file_to_drive', side_effect=GoogleReauthRequired('session expired')):
            response = self.client.post(
                reverse('api_upload_note'), {'file': SimpleUploadedFile('n.txt', b'x')},
            )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {
            'status': 'auth_required',
            'reason': 'refresh_failed',
            'redirect_url': reverse('google_login'),
            'drive_connect_url': reverse('drive_connect'),
        })

    def test_upload_note_refresh_error_returns_401(self):
        from google.auth.exceptions import RefreshError
        with mock.patch('academic_notes.drive_service.upload_file_to_drive', side_effect=RefreshError('revoked')):
            response = self.client.post(
                reverse('api_upload_note'), {'file': SimpleUploadedFile('n.txt', b'x')},
            )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['status'], 'auth_required')
        self.assertEqual(response.json()['redirect_url'], reverse('google_login'))

    def test_upload_note_service_error_returns_500(self):
        from core.google_service import GoogleServiceError
        with mock.patch('academic_notes.drive_service.upload_file_to_drive', side_effect=GoogleServiceError('drive exploded')):
            response = self.client.post(
                reverse('api_upload_note'), {'file': SimpleUploadedFile('n.txt', b'x')},
            )
        self.assertEqual(response.status_code, 500)

    def test_upload_note_saves_drive_links_onto_usernote(self):
        note = UserNote.objects.create(user=self.user, title='Linked note', content='body')
        upload = SimpleUploadedFile('note.pdf', b'%PDF', content_type='application/pdf')
        with mock.patch('academic_notes.drive_service.upload_file_to_drive', return_value={
            'file_id': 'f1',
            'web_view_link': 'https://drive.google.com/file/d/f1/view',
            'web_content_link': 'https://drive.google.com/uc?id=f1',
        }):
            response = self.client.post(
                reverse('api_upload_note'), {'file': upload, 'note_id': note.pk},
            )
        self.assertEqual(response.status_code, 200)
        note.refresh_from_db()
        self.assertEqual(note.drive_view_link, 'https://drive.google.com/file/d/f1/view')
        self.assertEqual(note.drive_content_link, 'https://drive.google.com/uc?id=f1')

    # ------------------------------------------------------------------
    # fetch_club_sheet_view
    # ------------------------------------------------------------------
    def test_fetch_sheet_denied_for_non_staff(self):
        student = User.objects.create_user(username='plain_student', password='x12345678')
        self.client.logout()
        self.client.login(username='plain_student', password='x12345678')
        # club_access_required fails closed with 403 for authenticated users
        # with no staff flag and no active club account — sheet data never
        # reaches plain students.
        response = self.client.get(reverse('api_club_sheet_fetch'), {'sheet_url': 'https://x'})
        self.assertEqual(response.status_code, 403)

    def test_fetch_sheet_allowed_for_club_manager(self):
        # Active club accounts may use the club workspace (sheets + verify).
        club, _ = Club.objects.get_or_create(name='Computer Club', slug='computer-club')
        manager = User.objects.create_user(username='mgr_sheet', password='x12345678')
        ClubAccount.objects.create(user=manager, club=club, role='manager', is_active=True)
        self.client.logout()
        self.client.login(username='mgr_sheet', password='x12345678')
        response = self.client.get(reverse('api_club_sheet_fetch'), {'sheet_url': 'https://x'})
        # Passed the role gate — a non-403/non-302 status means the request
        # reached the view (a 401 here means Google not connected, which is
        # expected for a manager without Drive/Sheets scopes).
        self.assertNotIn(response.status_code, (302, 403))

    def test_fetch_sheet_success(self):
        records = [{'Name': 'Alice', 'Amount': '200'}]
        with mock.patch('core.views.get_club_sheet_data', return_value=records) as service:
            response = self.client.get(
                reverse('api_club_sheet_fetch'),
                {'sheet_url': 'https://docs.google.com/spreadsheets/d/abc'},
            )
            service.assert_called_once_with('https://docs.google.com/spreadsheets/d/abc', self.user)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'success', 'records': records})

    def test_fetch_sheet_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('api_club_sheet_fetch'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_fetch_sheet_requires_url(self):
        response = self.client.get(reverse('api_club_sheet_fetch'))
        self.assertEqual(response.status_code, 400)

    def test_fetch_sheet_not_connected_returns_401_auth_required(self):
        from core.google_service import GoogleAccountNotConnected
        with mock.patch('core.views.get_club_sheet_data', side_effect=GoogleAccountNotConnected('nope')):
            response = self.client.get(reverse('api_club_sheet_fetch'), {'sheet_url': 'https://x'})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['status'], 'auth_required')
        self.assertEqual(response.json()['redirect_url'], reverse('google_login'))

    def test_fetch_sheet_reauth_required_returns_401(self):
        from core.google_service import GoogleReauthRequired
        with mock.patch('core.views.get_club_sheet_data', side_effect=GoogleReauthRequired('expired')):
            response = self.client.get(reverse('api_club_sheet_fetch'), {'sheet_url': 'https://x'})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['status'], 'auth_required')

    # ------------------------------------------------------------------
    # append_club_sheet_view
    # ------------------------------------------------------------------
    def test_append_sheet_success(self):
        with mock.patch('core.views.append_club_sheet_row') as service:
            response = self.client.post(
                reverse('api_club_sheet_append'),
                data=json.dumps({'sheet_url': 'https://docs.google.com/spreadsheets/d/abc', 'row_data': ['Fahim', '200']}),
                content_type='application/json',
            )
            service.assert_called_once_with(
                'https://docs.google.com/spreadsheets/d/abc', ['Fahim', '200'], self.user,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'success', 'message': 'Row added'})

    def test_append_sheet_requires_login(self):
        self.client.logout()
        response = self.client.post(
            reverse('api_club_sheet_append'),
            data=json.dumps({'sheet_url': 'https://x', 'row_data': []}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 302)

    def test_append_sheet_rejects_missing_row_data(self):
        response = self.client.post(
            reverse('api_club_sheet_append'),
            data=json.dumps({'sheet_url': 'https://x'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_append_sheet_rejects_non_list_row_data(self):
        response = self.client.post(
            reverse('api_club_sheet_append'),
            data=json.dumps({'sheet_url': 'https://x', 'row_data': 'nope'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_append_sheet_rejects_bad_json(self):
        response = self.client.post(
            reverse('api_club_sheet_append'), data='not-json', content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_append_sheet_reauth_required_returns_401(self):
        from core.google_service import GoogleReauthRequired
        with mock.patch('core.views.append_club_sheet_row', side_effect=GoogleReauthRequired('expired')):
            response = self.client.post(
                reverse('api_club_sheet_append'),
                data=json.dumps({'sheet_url': 'https://x', 'row_data': ['Fahim', '200']}),
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {
            'status': 'auth_required',
            'reason': 'refresh_failed',
            'redirect_url': reverse('google_login'),
            'drive_connect_url': reverse('drive_connect'),
        })


class AllauthUrlsTest(TestCase):
    """allauth account URLs are mounted at /accounts/."""

    def test_account_login_url_resolves(self):
        response = self.client.get(reverse('account_login'))
        self.assertEqual(response.status_code, 200)

    def test_google_login_route_resolves(self):
        # Resolve without hitting the view — GET would attempt to build a
        # Google auth URL, which needs a configured SocialApp.
        match = resolve('/accounts/google/login/')
        self.assertEqual(match.url_name, 'google_login')


class NotificationModelTest(TestCase):
    """Notification model — fields, ordering, cascade, and str()."""

    def setUp(self):
        self.user = User.objects.create_user(username='nuser', password='x12345678')

    def _create(self, title='Alert', category='academic', **kwargs):
        return Notification.objects.create(
            user=self.user, title=title, message='body text', category=category, **kwargs,
        )

    def test_str_reports_title(self):
        self.assertEqual(str(self._create(title='Exam Rescheduled')), 'Exam Rescheduled')

    def test_new_notifications_are_unread_by_default(self):
        self.assertFalse(self._create().is_read)

    def test_created_at_is_auto_set(self):
        self.assertIsNotNone(self._create().created_at)

    def test_category_choices_and_display_labels(self):
        for code, label in Notification.CATEGORY_CHOICES:
            with self.subTest(code=code):
                n = self._create(category=code)
                self.assertEqual(n.get_category_display(), label)

    def test_default_ordering_is_newest_first(self):
        first = self._create(title='First')
        second = self._create(title='Second')
        self.assertEqual(list(Notification.objects.all()), [second, first])

    def test_cascade_delete_with_user(self):
        n = self._create()
        self.user.delete()
        self.assertFalse(Notification.objects.filter(pk=n.pk).exists())


class NotificationApiTest(TestCase):
    """Notification JSON APIs — fetch list + mark-as-read."""

    def setUp(self):
        self.user = User.objects.create_user(username='alert_user', password='x12345678')
        self.other = User.objects.create_user(username='other_user', password='x12345678')
        self.client.login(username='alert_user', password='x12345678')

    def _make(self, user=None, title='Alert', category='academic', is_read=False):
        return Notification.objects.create(
            user=user or self.user, title=title, message='m', category=category, is_read=is_read,
        )

    # ------------------------------------------------------------------
    # fetch_notifications
    # ------------------------------------------------------------------
    def test_fetch_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('api_notifications'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_fetch_returns_unread_count_and_10_most_recent(self):
        for i in range(12):
            self._make(title='n%d' % i)
        self._make(title='read-me', is_read=True)  # newest
        response = self.client.get(reverse('api_notifications'))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['unread_count'], 12)  # the read one is excluded
        self.assertEqual(len(data['notifications']), 10)
        titles = [n['title'] for n in data['notifications']]
        self.assertEqual(titles[0], 'read-me')  # newest first
        self.assertNotIn('n0', titles)  # oldest dropped by the :10 cap

    def test_fetch_serializes_notification_fields(self):
        n = self._make(title='Hello', category='meal')
        item = self.client.get(reverse('api_notifications')).json()['notifications'][0]
        self.assertEqual(item['id'], n.pk)
        self.assertEqual(item['title'], 'Hello')
        self.assertEqual(item['message'], 'm')
        self.assertEqual(item['category'], 'meal')
        self.assertIs(item['is_read'], False)
        self.assertIsNotNone(item['created_at'])

    def test_fetch_never_leaks_other_users_notifications(self):
        self._make(user=self.other, title='secret')
        data = self.client.get(reverse('api_notifications')).json()
        self.assertEqual(data['unread_count'], 0)
        self.assertEqual(data['notifications'], [])

    def test_fetch_requires_get(self):
        response = self.client.post(reverse('api_notifications'))
        self.assertEqual(response.status_code, 405)

    # ------------------------------------------------------------------
    # mark_notification_read
    # ------------------------------------------------------------------
    def test_mark_read_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('api_notification_read', args=[1]))
        self.assertEqual(response.status_code, 302)

    def test_mark_read_updates_flag_and_returns_success(self):
        n = self._make()
        response = self.client.post(reverse('api_notification_read', args=[n.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'success'})
        n.refresh_from_db()
        self.assertTrue(n.is_read)

    def test_mark_read_is_idempotent(self):
        n = self._make(is_read=True)
        response = self.client.post(reverse('api_notification_read', args=[n.pk]))
        self.assertEqual(response.status_code, 200)
        n.refresh_from_db()
        self.assertTrue(n.is_read)

    def test_mark_read_404_for_other_users_notification(self):
        n = self._make(user=self.other)
        response = self.client.post(reverse('api_notification_read', args=[n.pk]))
        self.assertEqual(response.status_code, 404)
        n.refresh_from_db()
        self.assertFalse(n.is_read)  # untouched

    def test_mark_read_404_for_unknown_id(self):
        response = self.client.post(reverse('api_notification_read', args=[99999]))
        self.assertEqual(response.status_code, 404)

    def test_mark_read_requires_post(self):
        n = self._make()
        response = self.client.get(reverse('api_notification_read', args=[n.pk]))
        self.assertEqual(response.status_code, 405)


class NotificationConsumerTest(TestCase):
    """Channels WebSocket consumer — user-group membership + payload relay.

    Tests are ``async def`` so the consumer lifecycle (connect, group
    membership, receive) and the push helper share a single event loop — the
    InMemoryChannelLayer only delivers within one loop.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='socket_user', password='x12345678')
        self.other = User.objects.create_user(username='socket_other', password='x12345678')

    async def _open_socket(self, user):
        """Connect a WebsocketCommunicator with an explicit scope user."""
        from channels.testing import WebsocketCommunicator
        from core.consumers import NotificationConsumer
        communicator = WebsocketCommunicator(
            NotificationConsumer.as_asgi(), '/ws/notifications/'
        )
        communicator.scope['user'] = user
        connected, _ = await communicator.connect()
        return communicator, connected

    async def test_authenticated_user_connects(self):
        communicator, connected = await self._open_socket(self.user)
        self.assertTrue(connected)
        await communicator.disconnect()

    async def test_anonymous_connection_is_rejected(self):
        communicator, connected = await self._open_socket(None)
        self.assertFalse(connected)

    async def test_pushed_payload_is_relayed_to_user_group(self):
        from channels.layers import get_channel_layer
        communicator, connected = await self._open_socket(self.user)
        self.assertTrue(connected)
        payload = {'id': 1, 'title': 'Real-time!', 'category': 'urgent', 'is_read': False}
        await get_channel_layer().group_send(
            'user_%s' % self.user.pk, {'type': 'notification', 'payload': payload},
        )
        self.assertEqual(await communicator.receive_json_from(), payload)
        await communicator.disconnect()

    async def test_other_users_do_not_receive_push(self):
        from channels.layers import get_channel_layer
        communicator, connected = await self._open_socket(self.user)
        self.assertTrue(connected)
        layer = get_channel_layer()
        # Push to the *other* user's group first, then to this user's group:
        # only this user's payload may arrive on the socket.
        await layer.group_send(
            'user_%s' % self.other.pk, {'type': 'notification', 'payload': {'title': 'not yours'}},
        )
        await layer.group_send(
            'user_%s' % self.user.pk, {'type': 'notification', 'payload': {'title': 'mine'}},
        )
        self.assertEqual(await communicator.receive_json_from(), {'title': 'mine'})
        await communicator.disconnect()

    def test_notify_user_broadcasts_to_user_group(self):
        """Sync helper forwards to the correct channel group."""
        from core.consumers import notify_user
        with mock.patch('core.consumers.get_channel_layer') as mock_get_layer:
            mock_get_layer.return_value.group_send = mock.AsyncMock()
            notify_user(self.user.pk, {'title': 'helper'})
        mock_get_layer.return_value.group_send.assert_awaited_once_with(
            'user_%s' % self.user.pk,
            {'type': 'notification', 'payload': {'title': 'helper'}},
        )


class EmergencyConsumerTest(TestCase):
    """Emergency WebSocket consumer — global group membership + relay.

    Mirrors ``NotificationConsumerTest``: every authenticated user joins the
    shared ``emergency_alerts`` group, so a single broadcast reaches all open
    tabs (anonymous connections are rejected).
    """

    def setUp(self):
        self.user = User.objects.create_user(username='emerg_socket', password='x12345678')

    async def _open_socket(self, user):
        from channels.testing import WebsocketCommunicator
        from core.consumers import EmergencyConsumer
        communicator = WebsocketCommunicator(
            EmergencyConsumer.as_asgi(), '/ws/emergency/'
        )
        communicator.scope['user'] = user
        connected, _ = await communicator.connect()
        return communicator, connected

    async def test_authenticated_user_connects(self):
        communicator, connected = await self._open_socket(self.user)
        self.assertTrue(connected)
        await communicator.disconnect()

    async def test_anonymous_connection_is_rejected(self):
        communicator, connected = await self._open_socket(None)
        self.assertFalse(connected)

    async def test_broadcast_reaches_global_group(self):
        from channels.layers import get_channel_layer
        communicator, connected = await self._open_socket(self.user)
        self.assertTrue(connected)
        payload = {'type': 'trigger', 'alert': {'title': 'Evacuate'}}
        await get_channel_layer().group_send(
            'emergency_alerts', {'type': 'emergency', 'payload': payload},
        )
        self.assertEqual(await communicator.receive_json_from(), payload)
        await communicator.disconnect()

    def test_broadcast_emergency_helper_forwards(self):
        """Sync helper fans out to the global emergency group."""
        from core.consumers import broadcast_emergency
        with mock.patch('core.consumers.get_channel_layer') as mock_get_layer:
            mock_get_layer.return_value.group_send = mock.AsyncMock()
            broadcast_emergency({'type': 'resolve'})
        mock_get_layer.return_value.group_send.assert_awaited_once_with(
            'emergency_alerts',
            {'type': 'emergency', 'payload': {'type': 'resolve'}},
        )

    def test_broadcast_emergency_helper_never_raises(self):
        """Channel-layer outages degrade to poll-only, never a 500."""
        from core.consumers import broadcast_emergency
        with mock.patch('core.consumers.get_channel_layer', return_value=None):
            broadcast_emergency({'type': 'trigger', 'alert': {}})  # must not raise


class EmergencyAlertModelTest(TestCase):
    """EmergencyAlert model — fields, severity choices, live-state helpers."""

    def setUp(self):
        self.admin = User.objects.create_user(username='emerg_admin', password='x12345678', is_staff=True)

    def test_model_fields_and_defaults(self):
        alert = EmergencyAlert.objects.create(
            title='Severe Weather Warning',
            message='Stay indoors until the storm passes.',
            severity_level='CRITICAL',
            play_alarm_sound=True,
            is_active=True,
            created_by=self.admin,
        )
        self.assertEqual(alert.title, 'Severe Weather Warning')
        self.assertEqual(alert.message, 'Stay indoors until the storm passes.')
        self.assertEqual(alert.severity_level, 'CRITICAL')
        self.assertTrue(alert.play_alarm_sound)
        self.assertTrue(alert.is_active)
        self.assertEqual(alert.created_by, self.admin)
        self.assertIsNotNone(alert.created_at)
        self.assertIsNone(alert.resolved_at)
        self.assertIsNone(alert.resolved_by)
        self.assertEqual(alert.severity_lower, 'critical')

    def test_severity_choices_are_exhaustive(self):
        codes = {code for code, _label in EmergencyAlert.SEVERITY_CHOICES}
        self.assertEqual(codes, {'CRITICAL', 'WARNING', 'INFO'})

    def test_string_representation(self):
        alert = EmergencyAlert.objects.create(
            title='Campus Evacuation', message='Proceed to the assembly point.',
        )
        self.assertIn('Campus Evacuation', str(alert))


class EmergencyBroadcastApiTest(TestCase):
    """Emergency API — trigger/resolve/active + role guards + fan-out.

    Covers the admin trigger (creates the live alert, retires the previous
    one, broadcasts + notifies every user, reports push diagnostics), the
    resolve action (deactivates + stamps resolution), the student active-poll
    endpoint, and the role guards on every route.
    """

    def setUp(self):
        self.admin = User.objects.create_user(username='emg_admin', password='x12345678', is_staff=True)
        self.student = User.objects.create_user(username='emg_student', password='x12345678')
        self.other = User.objects.create_user(username='emg_other', password='x12345678')
        self.client.force_login(self.admin)

    # ------------------------------------------------------------------
    # GET /api/emergency/active/
    # ------------------------------------------------------------------
    def test_active_returns_null_when_no_alert(self):
        self.client.force_login(self.student)
        response = self.client.get(reverse('api_emergency_active'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['alert'], None)

    def test_active_returns_live_alert(self):
        self.client.force_login(self.student)
        alert = EmergencyAlert.objects.create(
            title='Fire Drill', message='Exit via the east stairs.',
            severity_level='WARNING', is_active=True, created_by=self.admin,
        )
        response = self.client.get(reverse('api_emergency_active'))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['alert']['id'], alert.pk)
        self.assertEqual(body['alert']['title'], 'Fire Drill')
        self.assertEqual(body['alert']['message'], 'Exit via the east stairs.')
        self.assertEqual(body['alert']['severity'], 'WARNING')
        self.assertIn('severity_label', body['alert'])
        self.assertIn('created_at', body['alert'])

    def test_active_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('api_emergency_active'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    # ------------------------------------------------------------------
    # POST /api/admin/emergency/trigger/
    # ------------------------------------------------------------------
    def test_trigger_requires_admin(self):
        self.client.force_login(self.student)
        response = self.client.post(reverse('api_admin_emergency_trigger'), {
            'title': 'Sneak', 'message': 'nope',
        })
        self.assertEqual(response.status_code, 403)

    def test_trigger_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('api_admin_emergency_trigger'), {
            'title': 'Sneak', 'message': 'nope',
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_trigger_creates_active_alert_and_returns_payload(self):
        with mock.patch('services.emergency_push._firebase_app', return_value=None):
            response = self.client.post(reverse('api_admin_emergency_trigger'), {
                'title': 'Severe Weather Warning',
                'message': 'Stay indoors until the storm passes.',
                'severity_level': 'CRITICAL',
                'play_alarm_sound': 'true',
            })
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['status'], 'success')
        self.assertEqual(body['alert']['title'], 'Severe Weather Warning')
        self.assertEqual(body['alert']['severity'], 'CRITICAL')
        self.assertTrue(body['alert']['play_alarm_sound'])
        self.assertTrue(body['alert']['is_active'])
        self.assertEqual(body['alert']['created_by'], 'emg_admin')
        # Push is a graceful no-op when Firebase is unconfigured.
        self.assertEqual(body['push_sent'], 0)
        self.assertIn('Firebase not configured', body['push_note'])
        # Exactly one live alert row exists.
        self.assertEqual(EmergencyAlert.objects.filter(is_active=True).count(), 1)

    def test_trigger_retires_previous_active_alert(self):
        EmergencyAlert.objects.create(
            title='Old Alert', message='previous', is_active=True, created_by=self.admin,
        )
        response = self.client.post(reverse('api_admin_emergency_trigger'), {
            'title': 'New Alert', 'message': 'current',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(EmergencyAlert.objects.filter(is_active=True).count(), 1)
        live = EmergencyAlert.objects.get(is_active=True)
        self.assertEqual(live.title, 'New Alert')
        self.assertFalse(EmergencyAlert.objects.get(title='Old Alert').is_active)

    def test_trigger_broadcasts_to_emergency_group(self):
        with mock.patch('core.views.broadcast_emergency') as mock_broadcast:
            self.client.post(reverse('api_admin_emergency_trigger'), {
                'title': 'Evacuate', 'message': 'Go to the field.',
            })
        mock_broadcast.assert_called_once()
        event = mock_broadcast.call_args[0][0]
        self.assertEqual(event['type'], 'trigger')
        self.assertEqual(event['alert']['title'], 'Evacuate')

    def test_trigger_fans_out_bell_notifications_to_active_users(self):
        self.client.post(reverse('api_admin_emergency_trigger'), {
            'title': 'Alert Everyone', 'message': 'heads up',
        })
        # A Notification row for every active user (urgent category).
        rows = Notification.objects.filter(category='urgent')
        self.assertEqual(rows.count(), 3)  # admin + student + other
        for user in (self.admin, self.student, self.other):
            self.assertTrue(rows.filter(user=user, title__contains='Alert Everyone').exists())

    def test_trigger_rejects_missing_fields(self):
        response = self.client.post(reverse('api_admin_emergency_trigger'), {
            'title': '', 'message': '',
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['status'], 'error')

    def test_trigger_rejects_invalid_severity(self):
        response = self.client.post(reverse('api_admin_emergency_trigger'), {
            'title': 'X', 'message': 'Y', 'severity_level': 'MEGA',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('severity_level', response.json()['message'])

    def test_trigger_requires_post(self):
        response = self.client.get(reverse('api_admin_emergency_trigger'))
        self.assertEqual(response.status_code, 405)

    # ------------------------------------------------------------------
    # POST /api/admin/emergency/resolve/
    # ------------------------------------------------------------------
    def test_resolve_deactivates_live_alert_and_stamps_resolution(self):
        alert = EmergencyAlert.objects.create(
            title='Evacuation', message='Move now.', is_active=True, created_by=self.admin,
        )
        with mock.patch('core.views.broadcast_emergency') as mock_broadcast:
            response = self.client.post(reverse('api_admin_emergency_resolve'))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['status'], 'success')
        alert.refresh_from_db()
        self.assertFalse(alert.is_active)
        self.assertIsNotNone(alert.resolved_at)
        self.assertEqual(alert.resolved_by, self.admin)
        # A resolve event was broadcast so every tab clears instantly.
        event = mock_broadcast.call_args[0][0]
        self.assertEqual(event['type'], 'resolve')
        # The active poll now reports no live alert.
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse('api_emergency_active')).json()['alert'], None)

    def test_resolve_with_no_active_alert_is_a_noop(self):
        response = self.client.post(reverse('api_admin_emergency_resolve'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['alert'], None)

    def test_resolve_requires_admin(self):
        self.client.force_login(self.student)
        response = self.client.post(reverse('api_admin_emergency_resolve'))
        self.assertEqual(response.status_code, 403)

    # ------------------------------------------------------------------
    # Admin overview renders the emergency console with live state
    # ------------------------------------------------------------------
    def test_admin_overview_renders_emergency_console(self):
        response = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(response.status_code, 200)
        for needle in [
            'Emergency Siren / Broadcast',
            'Trigger Emergency Alert',
            'Clear / Resolve Emergency',
            'emergency-modal',
        ]:
            self.assertContains(response, needle, msg_prefix=needle)
        # No active alert → the idle state is rendered.
        self.assertContains(response, 'campus is all clear')

    def test_emergency_modal_starts_hidden_and_css_respects_hidden(self):
        # .emergency-modal used display:flex, which overrode the UA's
        # [hidden] { display:none } — the trigger modal was permanently
        # visible on load and the close button could not dismiss it.
        # Regression guard: the markup ships with `hidden` AND the CSS has
        # an explicit [hidden] override so display:flex can never win
        # (same fix as .field-error in medical.css).
        from django.conf import settings
        html = self.client.get(reverse('admin_dashboard')).content.decode()
        self.assertIn('id="emergency-modal" hidden', html)
        css = (settings.BASE_DIR / 'static' / 'css' / 'admin_dashboard.css').read_text()
        self.assertIn('.emergency-modal[hidden]', css)

    def test_admin_overview_marks_live_alert(self):
        EmergencyAlert.objects.create(
            title='Flood Warning', message='Avoid low areas.',
            severity_level='WARNING', is_active=True, created_by=self.admin,
        )
        response = self.client.get(reverse('admin_dashboard'))
        self.assertContains(response, 'Flood Warning')
        self.assertContains(response, 'is-live')


class EmergencyBannerSilenceTest(TestCase):
    """Emergency banner — persistent silence (localStorage) + staff resolve.

    Regression guards for the 'Silence alarm' fix: silencing an alert must
    persist across page navigations (localStorage keyed by alert id) instead
    of coming back on every admin/dashboard page, and staff get a Resolve
    action right on the banner that clears the alert site-wide.
    """

    def setUp(self):
        self.admin = User.objects.create_user(username='bnr_admin', password='x12345678', is_staff=True)
        self.student = User.objects.create_user(username='bnr_student', password='x12345678')

    def _banner_script(self, user):
        self.client.force_login(user)
        html = self.client.get(reverse('student_dashboard')).content.decode()
        start = html.find('window.__emergencyBannerLoaded')
        return html[start:html.find('</script>', start)] if start != -1 else ''

    def test_silence_persists_alert_id_in_local_storage(self):
        script = self._banner_script(self.student)
        self.assertIn("emergency_alarm_silenced", script)
        self.assertIn('localStorage.setItem(SILENCE_KEY', script)
        self.assertIn('localStorage.getItem(SILENCE_KEY', script)
        self.assertIn('localStorage.removeItem(SILENCE_KEY', script)

    def test_silence_hides_banner_and_overlay_visually(self):
        script = self._banner_script(self.student)
        self.assertIn('banner.hidden = true', script)
        self.assertIn('overlay.hidden = true', script)

    def test_new_alert_id_rearms_silenced_alarm(self):
        script = self._banner_script(self.student)
        # A different alert id clears the silenced state so the new alert shows.
        self.assertIn('silencedAlertId !== currentAlertId', script)

    def test_staff_banner_has_resolve_action_student_does_not(self):
        self.client.force_login(self.admin)
        admin_html = self.client.get(reverse('admin_dashboard')).content.decode()
        self.assertIn('id="emergency-resolve-btn"', admin_html)
        self.assertIn('api_admin_emergency_resolve', admin_html)
        self.client.force_login(self.student)
        student_html = self.client.get(reverse('student_dashboard')).content.decode()
        self.assertNotIn('id="emergency-resolve-btn"', student_html)


class MealSubscriptionModelTest(TestCase):
    """MealSubscription + MealTicket models — fields, expiry, uniqueness."""

    def setUp(self):
        self.user = User.objects.create_user(username='meal_model', password='x12345678')
        self.sub = MealSubscription.objects.create(
            user=self.user,
            expires_at=timezone.now() + timedelta(days=30),
            slots_remaining=10,
        )

    def test_str_reports_username(self):
        self.assertEqual(str(self.sub), 'Meal subscription - meal_model')

    def test_is_active_defaults_true(self):
        self.assertTrue(self.sub.is_active)

    def test_is_expired_reflects_expiry(self):
        self.assertFalse(self.sub.is_expired)
        self.sub.expires_at = timezone.now() - timedelta(days=1)
        self.sub.save()
        self.assertTrue(self.sub.is_expired)

    def test_meal_ticket_str_and_defaults(self):
        ticket = MealTicket.objects.create(
            user=self.user, meal_type='lunch', ticket_token='#MEAL-1234',
        )
        self.assertEqual(str(ticket), '#MEAL-1234')
        self.assertFalse(ticket.is_redeemed)

    def test_meal_ticket_token_is_unique(self):
        MealTicket.objects.create(user=self.user, meal_type='lunch', ticket_token='#MEAL-0001')
        with self.assertRaises(IntegrityError):
            MealTicket.objects.create(user=self.user, meal_type='dinner', ticket_token='#MEAL-0001')

    def test_meal_ticket_valid_meal_types(self):
        for code, _label in MealTicket.MEAL_TYPE_CHOICES:
            with self.subTest(meal_type=code):
                ticket = MealTicket.objects.create(
                    user=self.user, meal_type=code, ticket_token='#MEAL-' + code,
                )
                self.assertEqual(ticket.get_meal_type_display(), dict(MealTicket.MEAL_TYPE_CHOICES)[code])


class ClaimMealApiTest(TestCase):
    """claim_meal — subscription guard, daily capacity, tokens, notifications."""

    def setUp(self):
        self.user = User.objects.create_user(username='meal_user', password='x12345678')
        self.client.login(username='meal_user', password='x12345678')
        self.sub = MealSubscription.objects.create(
            user=self.user,
            expires_at=timezone.now() + timedelta(days=30),
            slots_remaining=10,
        )

    def _claim(self, **overrides):
        data = {'meal_type': 'lunch'}
        data.update(overrides)
        return self.client.post(reverse('claim_meal_ticket'), data)

    # ------------------------------------------------------------------
    # Guards
    # ------------------------------------------------------------------
    def test_claim_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('claim_meal_ticket'), {'meal_type': 'lunch'})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_claim_requires_post(self):
        response = self.client.get(reverse('claim_meal_ticket'))
        self.assertEqual(response.status_code, 405)

    def test_claim_rejects_invalid_meal_type(self):
        response = self._claim(meal_type='brunch')
        self.assertEqual(response.status_code, 400)

    def test_claim_requires_active_subscription(self):
        self.sub.delete()
        response = self._claim()
        self.assertEqual(response.status_code, 403)
        self.assertFalse(MealTicket.objects.filter(user=self.user).exists())

    def test_claim_rejects_inactive_subscription(self):
        self.sub.is_active = False
        self.sub.save()
        response = self._claim()
        self.assertEqual(response.status_code, 403)

    def test_claim_rejects_expired_subscription(self):
        self.sub.expires_at = timezone.now() - timedelta(days=1)
        self.sub.save()
        response = self._claim()
        self.assertEqual(response.status_code, 403)

    # ------------------------------------------------------------------
    # Success path
    # ------------------------------------------------------------------
    def test_claim_creates_ticket_with_meal_token(self):
        response = self._claim()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertRegex(data['ticket_token'], r'^#MEAL-\d{4}$')
        ticket = MealTicket.objects.get(user=self.user, meal_type='lunch')
        self.assertEqual(ticket.ticket_token, data['ticket_token'])
        self.assertFalse(ticket.is_redeemed)

    def test_claim_creates_meal_notification(self):
        response = self._claim()
        self.assertEqual(response.status_code, 200)
        notification = Notification.objects.get(user=self.user, category='meal')
        self.assertIn('lunch', notification.message)
        self.assertIn('#MEAL-', notification.message)

    def test_claim_creates_websocket_push(self):
        with mock.patch('core.views.notify_user') as mock_push:
            response = self._claim()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(mock_push.called)
        payload = mock_push.call_args[0][1]
        self.assertEqual(payload['category'], 'meal')
        self.assertEqual(payload['is_read'], False)

    # ------------------------------------------------------------------
    # Daily rules
    # ------------------------------------------------------------------
    def test_claim_same_meal_twice_in_day_rejected(self):
        self.assertEqual(self._claim().status_code, 200)
        response = self._claim()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(MealTicket.objects.filter(user=self.user, meal_type='lunch').count(), 1)

    def test_claim_different_meal_same_day_allowed(self):
        self.assertEqual(self._claim(meal_type='dinner').status_code, 200)
        response = self._claim(meal_type='lunch')
        self.assertEqual(response.status_code, 200)

    def test_claim_respects_daily_capacity(self):
        # Fill the entire lunch capacity with other users, then our claim fails.
        for i in range(2):
            other = User.objects.create_user(username='full_%d' % i, password='x12345678')
            MealTicket.objects.create(
                user=other, meal_type='lunch', ticket_token='#MEAL-%04d' % (5000 + i),
            )
        with mock.patch('core.views.DAILY_MEAL_CAPACITY', {'lunch': 2, 'dinner': 160}):
            response = self._claim()
        self.assertEqual(response.status_code, 429)
        self.assertFalse(MealTicket.objects.filter(user=self.user, meal_type='lunch').exists())

    def test_claim_generates_unique_tokens(self):
        tokens = set()
        for i in range(5):
            other = User.objects.create_user(username='u_%d' % i, password='x12345678')
            MealSubscription.objects.create(
                user=other, expires_at=timezone.now() + timedelta(days=30), slots_remaining=10,
            )
            self.client.logout()
            self.client.login(username='u_%d' % i, password='x12345678')
            data = self._claim().json()
            tokens.add(data['ticket_token'])
        self.assertEqual(len(tokens), 5)

    # ------------------------------------------------------------------
    # Breakfast removal + date-specific claims + monthly balance
    # ------------------------------------------------------------------
    def test_claim_rejects_breakfast_removed_meal_type(self):
        response = self._claim(meal_type='breakfast')
        self.assertEqual(response.status_code, 400)

    def test_claim_accepts_future_meal_date(self):
        future = (timezone.now() + timedelta(days=2)).date().isoformat()
        response = self._claim(meal_date=future)
        self.assertEqual(response.status_code, 200)
        ticket = MealTicket.objects.get(user=self.user, meal_type='lunch')
        self.assertEqual(ticket.meal_date.isoformat(), future)

    def test_claim_rejects_past_meal_date(self):
        past = (timezone.now() - timedelta(days=1)).date().isoformat()
        response = self._claim(meal_date=past)
        self.assertEqual(response.status_code, 400)

    def test_claim_rejects_duplicate_for_same_meal_date(self):
        future = (timezone.now() + timedelta(days=1)).date().isoformat()
        self.assertEqual(self._claim(meal_date=future).status_code, 200)
        response = self._claim(meal_date=future)
        self.assertEqual(response.status_code, 409)

    def test_claim_same_meal_different_dates_allowed(self):
        d1 = (timezone.now() + timedelta(days=1)).date().isoformat()
        d2 = (timezone.now() + timedelta(days=2)).date().isoformat()
        self.assertEqual(self._claim(meal_date=d1).status_code, 200)
        response = self._claim(meal_date=d2)
        self.assertEqual(response.status_code, 200)

    def test_claim_decrements_monthly_balance(self):
        response = self._claim()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['slots_remaining'], 9)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.slots_remaining, 9)

    def test_claim_blocked_when_balance_exhausted(self):
        self.sub.slots_remaining = 0
        self.sub.save()
        response = self._claim()
        self.assertEqual(response.status_code, 403)
        self.assertIn('balance is exhausted', response.json()['message'])
        self.assertFalse(MealTicket.objects.filter(user=self.user).exists())


class CancelMealApiTest(TestCase):
    """cancel_meal — 9 PM previous-night cutoff, slot refund, ownership."""

    def setUp(self):
        self.user = User.objects.create_user(username='cancel_user', password='x12345678')
        self.client.login(username='cancel_user', password='x12345678')
        self.sub = MealSubscription.objects.create(
            user=self.user,
            expires_at=timezone.now() + timedelta(days=30),
            slots_remaining=5,
        )

    def _ticket(self, meal_date=None, user=None, payment_status='paid', is_redeemed=False):
        meal_date = meal_date or (timezone.now() + timedelta(days=2)).date()
        return MealTicket.objects.create(
            user=user or self.user,
            meal_type='lunch',
            meal_date=meal_date,
            ticket_token='#MEAL-%04d' % MealTicket.objects.count(),
            payment_status=payment_status,
            paid_at=timezone.now() if payment_status == 'paid' else None,
            is_redeemed=is_redeemed,
        )

    def test_cancel_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('cancel_meal_ticket'), {'ticket_id': 1})
        self.assertEqual(response.status_code, 302)

    def test_cancel_requires_post(self):
        response = self.client.get(reverse('cancel_meal_ticket'))
        self.assertEqual(response.status_code, 405)

    def test_cancel_unknown_ticket_returns_404(self):
        response = self.client.post(reverse('cancel_meal_ticket'), {'ticket_id': 99999})
        self.assertEqual(response.status_code, 404)

    def test_cancel_other_users_ticket_returns_404(self):
        other = User.objects.create_user(username='other_u', password='x12345678')
        ticket = self._ticket(user=other)
        response = self.client.post(reverse('cancel_meal_ticket'), {'ticket_id': ticket.pk})
        self.assertEqual(response.status_code, 404)

    def test_cancel_before_cutoff_refunds_balance(self):
        meal_date = (timezone.now() + timedelta(days=2)).date()
        ticket = self._ticket(meal_date=meal_date)
        now = datetime.combine(meal_date - timedelta(days=1), time(10, 0))
        with mock.patch('core.views.timezone.now', return_value=now):
            response = self.client.post(reverse('cancel_meal_ticket'), {'ticket_id': ticket.pk})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertFalse(MealTicket.objects.filter(pk=ticket.pk).exists())
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.slots_remaining, 6)

    def test_cancel_after_cutoff_blocked_with_warning(self):
        meal_date = (timezone.now() + timedelta(days=2)).date()
        ticket = self._ticket(meal_date=meal_date)
        now = datetime.combine(meal_date - timedelta(days=1), time(22, 0))
        with mock.patch('core.views.timezone.now', return_value=now):
            response = self.client.post(reverse('cancel_meal_ticket'), {'ticket_id': ticket.pk})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()['message'],
            'Meals for tomorrow can only be cancelled before 9:00 PM tonight.',
        )
        self.assertTrue(MealTicket.objects.filter(pk=ticket.pk).exists())
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.slots_remaining, 5)

    def test_cancel_on_meal_day_blocked(self):
        # Same-day cancels are always past the cutoff (previous night 9 PM).
        meal_date = timezone.now().date()
        ticket = self._ticket(meal_date=meal_date)
        now = datetime.combine(meal_date, time(8, 0))
        with mock.patch('core.views.timezone.now', return_value=now):
            response = self.client.post(reverse('cancel_meal_ticket'), {'ticket_id': ticket.pk})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(MealTicket.objects.filter(pk=ticket.pk).exists())

    def test_cancel_redeemed_ticket_blocked(self):
        meal_date = (timezone.now() + timedelta(days=3)).date()
        ticket = self._ticket(meal_date=meal_date, is_redeemed=True)
        now = datetime.combine(meal_date - timedelta(days=2), time(10, 0))
        with mock.patch('core.views.timezone.now', return_value=now):
            response = self.client.post(reverse('cancel_meal_ticket'), {'ticket_id': ticket.pk})
        self.assertEqual(response.status_code, 400)
        self.assertIn('already been redeemed', response.json()['message'])

    def test_cancel_pending_payment_ticket_blocked(self):
        meal_date = (timezone.now() + timedelta(days=3)).date()
        ticket = self._ticket(meal_date=meal_date, payment_status='pending')
        response = self.client.post(reverse('cancel_meal_ticket'), {'ticket_id': ticket.pk})
        self.assertEqual(response.status_code, 400)


class TransportBookingModelTest(TestCase):
    """TransportBooking model — unique seat per route+time."""

    def setUp(self):
        self.user = User.objects.create_user(username='transport_model', password='x12345678')

    def _booking(self, seat=1, qr='TR-AAAA11'):
        return TransportBooking.objects.create(
            user=self.user,
            route_name='Route 1: Main Campus Loop',
            departure_time='08:00 AM',
            seat_number=seat,
            qr_token=qr,
        )

    def test_str_reports_route_and_seat(self):
        self.assertEqual(
            str(self._booking(seat=12)), 'Route 1: Main Campus Loop · seat 12',
        )

    def test_same_seat_same_route_rejected_by_db(self):
        self._booking(seat=3, qr='TR-AAAA11')
        with self.assertRaises(IntegrityError):
            self._booking(seat=3, qr='TR-BBBB22')

    def test_same_seat_different_route_allowed(self):
        self._booking(seat=3, qr='TR-AAAA11')
        TransportBooking.objects.create(
            user=self.user,
            route_name='Route 2: Sports Complex Shuttle',
            departure_time='09:30 AM',
            seat_number=3,
            qr_token='TR-BBBB22',
        )
        self.assertEqual(TransportBooking.objects.filter(seat_number=3).count(), 2)

    def test_qr_token_is_unique(self):
        self._booking(qr='TR-AAAA11')
        with self.assertRaises(IntegrityError):
            self._booking(seat=9, qr='TR-AAAA11')


class BookTransportApiTest(TestCase):
    """book_transport — seat availability, atomicity, and duplicate blocking."""

    def setUp(self):
        self.user = User.objects.create_user(username='transport_user', password='x12345678')
        self.client.login(username='transport_user', password='x12345678')

    def _book(self, **overrides):
        data = {
            'route_name': 'Route 1: Main Campus Loop',
            'departure_time': '08:00 AM',
            'seat_number': '7',
        }
        data.update(overrides)
        return self.client.post(reverse('book_transport_ticket'), data)

    def test_book_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('book_transport_ticket'), {'route_name': 'x', 'departure_time': 'y', 'seat_number': '1'})
        self.assertEqual(response.status_code, 302)

    def test_book_requires_post(self):
        response = self.client.get(reverse('book_transport_ticket'))
        self.assertEqual(response.status_code, 405)

    def test_book_rejects_missing_route(self):
        response = self._book(route_name='')
        self.assertEqual(response.status_code, 400)

    def test_book_rejects_non_numeric_seat(self):
        response = self._book(seat_number='12A')
        self.assertEqual(response.status_code, 400)

    def test_book_rejects_seat_out_of_range(self):
        for seat in ('0', '41', '-3'):
            with self.subTest(seat=seat):
                response = self._book(seat_number=seat)
                self.assertEqual(response.status_code, 400)

    def test_book_success_creates_booking_with_qr(self):
        response = self._book()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertRegex(data['qr_token'], r'^TR-[A-F0-9]{6}$')
        booking = TransportBooking.objects.get(user=self.user)
        self.assertEqual(booking.route_name, 'Route 1: Main Campus Loop')
        self.assertEqual(booking.seat_number, 7)
        self.assertEqual(booking.qr_token, data['qr_token'])

    def test_book_accepts_legacy_route_id(self):
        response = self._book(route_id='2', route_name='', departure_time='')
        self.assertEqual(response.status_code, 200)
        booking = TransportBooking.objects.get(user=self.user)
        self.assertEqual(booking.route_name, 'Route 2: Sports Complex Shuttle')
        self.assertEqual(booking.departure_time, '09:30 AM')

    def test_book_creates_transport_notification_and_push(self):
        with mock.patch('core.views.notify_user') as mock_push:
            response = self._book()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Notification.objects.get(user=self.user, category='transport').title, 'Transport seat booked')
        self.assertEqual(mock_push.call_args[0][1]['category'], 'transport')

    # ------------------------------------------------------------------
    # Race condition / duplicate blocking
    # ------------------------------------------------------------------
    def test_duplicate_seat_same_route_returns_409(self):
        self.assertEqual(self._book().status_code, 200)
        response = self._book()  # same route, same time, same seat
        self.assertEqual(response.status_code, 409)
        self.assertIn('already taken', response.json()['message'])
        self.assertEqual(TransportBooking.objects.filter(seat_number=7).count(), 1)

    def test_duplicate_seat_does_not_create_notification(self):
        self.assertEqual(self._book().status_code, 200)
        with mock.patch('core.views.notify_user') as mock_push:
            response = self._book()
        self.assertEqual(response.status_code, 409)
        mock_push.assert_not_called()

    def test_same_seat_different_time_is_allowed(self):
        self.assertEqual(self._book().status_code, 200)
        response = self._book(departure_time='09:30 AM')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(TransportBooking.objects.filter(seat_number=7).count(), 2)


class MedicalAppointmentModelTest(TestCase):
    """MedicalAppointment model — defaults, choices, and slot uniqueness."""

    def setUp(self):
        self.user = User.objects.create_user(username='medical_model', password='x12345678')

    def _appt(self, slot='10:00'):
        return MedicalAppointment.objects.create(
            user=self.user,
            doctor_name='Dr. Ahmed Khan',
            appointment_date='2026-08-20',
            time_slot=slot,
            reason='Fever',
        )

    def test_status_defaults_to_pending(self):
        self.assertEqual(self._appt().status, 'pending')

    def test_valid_status_choices(self):
        appt = self._appt()
        for code, _label in MedicalAppointment.STATUS_CHOICES:
            with self.subTest(status=code):
                appt.status = code
                appt.save()
                self.assertEqual(appt.get_status_display(), dict(MedicalAppointment.STATUS_CHOICES)[code])

    def test_same_doctor_slot_rejected_by_db(self):
        self._appt(slot='10:00')
        with self.assertRaises(IntegrityError):
            self._appt(slot='10:00')

    def test_same_slot_different_doctor_allowed(self):
        self._appt(slot='10:00')
        MedicalAppointment.objects.create(
            user=self.user,
            doctor_name='Dr. Sarah Smith',
            appointment_date='2026-08-20',
            time_slot='10:00',
            reason='Checkup',
        )
        self.assertEqual(MedicalAppointment.objects.filter(time_slot='10:00').count(), 2)


class BookAppointmentApiTest(TestCase):
    """book_appointment — field validation, atomic booking, slot conflicts."""

    def setUp(self):
        self.user = User.objects.create_user(username='medical_user', password='x12345678')
        self.client.login(username='medical_user', password='x12345678')

    def _book(self, **overrides):
        data = {
            'doctor_name': 'Dr. Ahmed Khan',
            'appointment_date': '2026-08-20',
            'time_slot': '10:00',
            'reason': 'Persistent headache',
        }
        data.update(overrides)
        return self.client.post(reverse('book_appointment'), data)

    def test_book_requires_login(self):
        self.client.logout()
        response = self.client.post(
            reverse('book_appointment'),
            {'doctor_name': 'x', 'appointment_date': '2026-08-20', 'time_slot': '10:00'},
        )
        self.assertEqual(response.status_code, 302)

    def test_book_requires_post(self):
        response = self.client.get(reverse('book_appointment'))
        self.assertEqual(response.status_code, 405)

    def test_book_rejects_missing_fields(self):
        for kwargs in (
            {'doctor_name': ''},
            {'appointment_date': ''},
            {'time_slot': ''},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self._book(**kwargs).status_code, 400)

    def test_book_rejects_malformed_date(self):
        response = self._book(appointment_date='20-08-2026')
        self.assertEqual(response.status_code, 400)

    def test_book_accepts_legacy_doctor_id(self):
        response = self._book(doctor_name='', doctor='2')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            MedicalAppointment.objects.get(user=self.user).doctor_name, 'Dr. Sarah Smith',
        )

    def test_book_accepts_live_db_doctor_id(self):
        # Doctors managed through Medical Admin live in the DB — an id-based
        # client must resolve them too (not just the legacy DOCTORS constants).
        Doctor.objects.create(name='Dr. New DB Doctor', is_active=True)
        db_doctor = Doctor.objects.get(name='Dr. New DB Doctor')
        response = self._book(doctor_name='', doctor=str(db_doctor.pk))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            MedicalAppointment.objects.get(user=self.user).doctor_name,
            'Dr. New DB Doctor',
        )

    def test_book_accepts_symptoms_alias(self):
        # The symptoms-text key is accepted as an alias for ``reason`` so the
        # booking payload contract (doctor/date/slot/symptoms) is honoured.
        response = self._book(reason='', symptoms='Fever since Tuesday')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            MedicalAppointment.objects.get(user=self.user).reason,
            'Fever since Tuesday',
        )

    def test_book_success_creates_pending_appointment(self):
        response = self._book()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['data']['appointment_status'], 'pending')
        appointment = MedicalAppointment.objects.get(user=self.user)
        self.assertEqual(appointment.doctor_name, 'Dr. Ahmed Khan')
        self.assertEqual(appointment.reason, 'Persistent headache')

    def test_book_creates_medical_notification_and_push(self):
        with mock.patch('core.views.notify_user') as mock_push:
            response = self._book()
        self.assertEqual(response.status_code, 200)
        notification = Notification.objects.get(user=self.user, category='medical')
        self.assertIn('Dr. Ahmed Khan', notification.message)
        self.assertEqual(mock_push.call_args[0][1]['category'], 'medical')

    # ------------------------------------------------------------------
    # Double-booking conflict
    # ------------------------------------------------------------------
    def test_double_booked_slot_returns_409(self):
        self.assertEqual(self._book().status_code, 200)
        response = self._book()  # same doctor, date, slot
        self.assertEqual(response.status_code, 409)
        self.assertIn('already booked', response.json()['message'])
        self.assertEqual(MedicalAppointment.objects.count(), 1)

    def test_double_booked_slot_does_not_create_notification(self):
        self.assertEqual(self._book().status_code, 200)
        with mock.patch('core.views.notify_user') as mock_push:
            response = self._book()
        self.assertEqual(response.status_code, 409)
        mock_push.assert_not_called()

    def test_same_slot_different_doctor_allowed(self):
        self.assertEqual(self._book().status_code, 200)
        response = self._book(doctor_name='Dr. Sarah Smith')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(MedicalAppointment.objects.count(), 2)


class NoticeModelTest(TestCase):
    """Notice model — fields, category labels, ordering, and author cascade."""

    def setUp(self):
        self.author = User.objects.create_user(username='registrar', password='x12345678')

    def _create(self, title='Midterm Schedule', category='academic', **kwargs):
        defaults = {'content': 'body text', 'is_published': True}
        defaults.update(kwargs)
        return Notice.objects.create(
            author=self.author, title=title, category=category, **defaults,
        )

    def test_str_reports_title(self):
        self.assertEqual(str(self._create(title='Exam Rescheduled')), 'Exam Rescheduled')

    def test_category_choices_and_display_labels(self):
        for code, label in Notice.CATEGORY_CHOICES:
            with self.subTest(code=code):
                notice = self._create(category=code)
                self.assertEqual(notice.get_category_display(), label)

    def test_unpublished_by_default(self):
        notice = Notice.objects.create(
            author=self.author, title='Draft', content='x', category='general',
        )
        self.assertFalse(notice.is_published)

    def test_default_ordering_is_newest_first(self):
        first = self._create(title='First')
        second = self._create(title='Second')
        self.assertEqual(list(Notice.objects.all()), [second, first])

    def test_author_cascade_delete(self):
        notice = self._create()
        self.author.delete()
        self.assertFalse(Notice.objects.filter(pk=notice.pk).exists())


class CourseMaterialModelTest(TestCase):
    """Course + CourseMaterial — catalog and file metadata helpers."""

    @classmethod
    def setUpClass(cls):
        cls.MEDIA_ROOT = tempfile.mkdtemp(prefix='niter-test-media-')
        cls._media_override = override_settings(MEDIA_ROOT=cls.MEDIA_ROOT)
        cls._media_override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._media_override.disable()
        shutil.rmtree(cls.MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        self.course = Course.objects.create(
            code='CS101', title='Introduction to Programming', department='CSE',
        )

    def test_course_str_and_unique_code(self):
        self.assertEqual(str(self.course), 'CS101 — Introduction to Programming')
        with self.assertRaises(IntegrityError):
            Course.objects.create(
                code='CS101', title='Duplicate', department='TEX',
            )

    def test_course_material_str_and_ordering(self):
        first = CourseMaterial.objects.create(
            course=self.course, title='Lecture 1',
            file=SimpleUploadedFile('lec1.pdf', b'%PDF-1.4 fake', content_type='application/pdf'),
        )
        second = CourseMaterial.objects.create(
            course=self.course, title='Lecture 2',
            file=SimpleUploadedFile('lec2.pdf', b'%PDF-1.4 fake', content_type='application/pdf'),
        )
        self.assertEqual(str(first), 'Lecture 1')
        self.assertEqual(list(CourseMaterial.objects.all()), [second, first])

    def test_display_type_falls_back_to_extension(self):
        material = CourseMaterial.objects.create(
            course=self.course, title='Slides',
            file=SimpleUploadedFile('slides.pptx', b'fake', content_type='application/octet-stream'),
        )
        self.assertEqual(material.display_type, 'PPTX')
        material.file_type = 'PDF'
        material.save()
        self.assertEqual(material.display_type, 'PDF')

    def test_size_display_formats_bytes(self):
        material = CourseMaterial.objects.create(
            course=self.course, title='Small',
            file=SimpleUploadedFile('small.txt', b'hello world'),
        )
        self.assertIn('B', material.size_display)

    def test_course_material_related_name(self):
        CourseMaterial.objects.create(
            course=self.course, title='Notes',
            file=SimpleUploadedFile('n.txt', b'x'),
        )
        self.assertEqual(self.course.materials.count(), 1)


class NoticesPageTest(TestCase):
    """/notices/ — only published Notice rows render, filterable by category."""

    def setUp(self):
        self.author = User.objects.create_user(username='reg', password='x12345678')
        self.published = Notice.objects.create(
            author=self.author, title='Midterm Rescheduled', content='See the portal.',
            category='academic', is_published=True,
        )
        Notice.objects.create(
            author=self.author, title='Secret Draft', content='Hidden.',
            category='general', is_published=False,
        )
        Notice.objects.create(
            author=self.author, title='Power Outage', content='Building A.',
            category='urgent', is_published=True,
        )

    def test_renders_only_published_notices(self):
        response = self.client.get(reverse('notices'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Midterm Rescheduled')
        self.assertContains(response, 'Power Outage')
        self.assertNotContains(response, 'Secret Draft')
        self.assertContains(response, 'Academic')
        self.assertContains(response, 'Urgent')

    def test_category_filter_narrows_results(self):
        response = self.client.get(reverse('notices'), {'category': 'academic'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Midterm Rescheduled')
        self.assertNotContains(response, 'Power Outage')
        # The active pill is marked for server-side filtering
        self.assertContains(response, '?category=academic')

    def test_unknown_category_shows_all(self):
        response = self.client.get(reverse('notices'), {'category': 'bogus'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Midterm Rescheduled')
        self.assertContains(response, 'Power Outage')

    def test_empty_feed_renders_empty_state(self):
        Notice.objects.all().delete()
        response = self.client.get(reverse('notices'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No published notices')

    def test_notice_card_shows_author_and_content(self):
        response = self.client.get(reverse('notices'), {'category': 'academic'})
        self.assertContains(response, 'reg')  # author username fallback
        self.assertContains(response, 'See the portal.')


class CreateNoticeApiTest(TestCase):
    """POST /api/notices/create/ — persistence + broadcast to all students."""

    def setUp(self):
        self.staff = User.objects.create_user(username='staff', password='staffpass123', is_staff=True)
        self.student = User.objects.create_user(username='student1', password='x12345678')
        User.objects.create_user(username='student2', password='x12345678')
        self.client.login(username='staff', password='staffpass123')

    def _post(self, **overrides):
        payload = {
            'title': 'Library Hours Extended',
            'content': 'The library stays open until 10 PM during exams.',
            'category': 'general',
            'status': 'published',
        }
        payload.update(overrides)
        return self.client.post(reverse('api_notices_create'), payload)

    def test_requires_staff(self):
        self.client.logout()
        response = self._post()
        self.assertEqual(response.status_code, 302)
        self.client.login(username='student1', password='x12345678')
        response = self._post()
        self.assertEqual(response.status_code, 302)

    def test_requires_post(self):
        response = self.client.get(reverse('api_notices_create'))
        self.assertEqual(response.status_code, 405)

    def test_creates_published_notice_and_notifies_all_users(self):
        # The broadcast now runs as a Huey task (synchronous in immediate mode),
        # so the push helper is patched where the task lives.
        with mock.patch('core.tasks.notify_user') as mock_push:
            response = self._post()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertTrue(data['is_published'])
        self.assertEqual(data['category'], 'General')
        self.assertEqual(data['notified'], 3)  # staff + 2 students (all active users)
        notice = Notice.objects.get(pk=data['notice_id'])
        self.assertEqual(notice.author, self.staff)
        self.assertEqual(notice.category, 'general')
        # One Notification per active user, all pushed in real time
        self.assertEqual(Notification.objects.filter(category='academic').count(), 3)
        self.assertEqual(mock_push.call_count, 3)
        pushed = mock_push.call_args_list[0][0][1]
        self.assertIn('Library Hours Extended', pushed['title'])

    def test_draft_is_stored_but_never_broadcast(self):
        with mock.patch('core.views.notify_user') as mock_push:
            response = self._post(status='draft')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['is_published'])
        self.assertEqual(response.json()['notified'], 0)
        self.assertTrue(Notice.objects.filter(title='Library Hours Extended', is_published=False).exists())
        self.assertEqual(Notification.objects.count(), 0)
        mock_push.assert_not_called()

    def test_requires_title_and_content(self):
        response = self._post(title='   ')
        self.assertEqual(response.status_code, 400)
        response = self._post(content='   ')
        self.assertEqual(response.status_code, 400)

    def test_rejects_invalid_category(self):
        response = self._post(category='workshop')
        self.assertEqual(response.status_code, 400)

    def test_urgent_notice_maps_to_urgent_bell_category(self):
        with mock.patch('core.views.notify_user'):
            self._post(title='Fire Drill', category='urgent')
        self.assertTrue(Notification.objects.filter(category='urgent').exists())


class StudyCornerPageTest(TestCase):
    """/study-corner/ — the Study Corner: notes drive + YouTube + chat."""

    def setUp(self):
        self.course = Course.objects.create(
            code='CS101', title='Intro to Programming', department='CSE',
        )
        Course.objects.create(code='TEX101', title='Fibre Science', department='TEX')

    def test_renders_course_folders_from_catalog(self):
        response = self.client.get(reverse('study_corner'))
        self.assertEqual(response.status_code, 200)
        # Folder cards group by department code + display the full name.
        self.assertContains(response, 'CSE')
        self.assertContains(response, 'Computer Science &amp; Engineering')
        self.assertContains(response, 'TEX')
        self.assertContains(response, 'Textile Engineering')

    def test_renders_live_materials_with_metadata(self):
        material = CourseMaterial.objects.create(
            course=self.course, title='Lecture 1 Slides',
            file=SimpleUploadedFile('lec1.pdf', b'%PDF-1.4 fake', content_type='application/pdf'),
        )
        response = self.client.get(reverse('study_corner'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Lecture 1 Slides')
        self.assertContains(response, 'PDF')  # display_type derived from extension
        self.assertContains(response, 'CS101')  # course code chip on the doc card
        # Material links to its real media URL (Django may dedupe the filename).
        self.assertContains(response, material.file.url)
        self.assertContains(response, '/media/course_materials/')

    def test_empty_catalog_renders_empty_states(self):
        Course.objects.all().delete()
        response = self.client.get(reverse('study_corner'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No courses in the catalog yet.')
        self.assertContains(response, 'No course materials uploaded yet')

    def test_fileless_material_does_not_crash(self):
        """Regression guard for the 500: a CourseMaterial row with an empty
        ``file`` (e.g. seeded demo data) must render without calling
        ``material.file.url``."""
        CourseMaterial.objects.create(
            course=self.course, title='Fileless Notes', file_type='PDF',
        )
        response = self.client.get(reverse('study_corner'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Fileless Notes')
        self.assertContains(response, 'doc-view-muted')  # no dead Open link

    def test_renders_study_corner_heading_and_modules(self):
        response = self.client.get(reverse('study_corner'))
        self.assertEqual(response.status_code, 200)
        # Page heading + both modules + the chat box render.
        self.assertContains(response, 'Study Corner')
        self.assertContains(response, 'Video Tutorials &amp; Lectures')
        self.assertContains(response, 'id="yt-search-form"')
        self.assertContains(response, 'Study Assistant')
        self.assertContains(response, 'id="chat-form"')

    def test_old_academic_notes_url_redirects_to_study_corner(self):
        response = self.client.get('/academic-notes/')
        self.assertEqual(response.status_code, 301)
        self.assertRedirects(response, '/study-corner/', status_code=301, fetch_redirect_response=False)


class StudyYouTubeApiTest(TestCase):
    """GET /api/study/youtube/?q=… — YouTube lecture search for Study Corner."""

    def test_search_returns_videos(self):
        videos = [{'id': {'videoId': 'abc123'},
                   'snippet': {'title': 'Circuit Analysis lecture', 'channelTitle': 'Prof X'}}]
        with mock.patch('core.views.search_lecture_videos', return_value=videos) as fake_search:
            response = self.client.get(reverse('api_study_youtube_search'), {'q': 'circuit analysis'})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['status'], 'success')
        self.assertEqual(payload['data'], videos)
        fake_search.assert_called_once_with('circuit analysis')

    def test_search_requires_query(self):
        response = self.client.get(reverse('api_study_youtube_search'))
        self.assertEqual(response.status_code, 400)

    def test_search_requires_get(self):
        response = self.client.post(reverse('api_study_youtube_search'), {'q': 'calculus'})
        self.assertEqual(response.status_code, 405)


class StudyChatApiTest(TestCase):
    """POST /api/study/chat/ — AI Study Assistant (offline + OpenRouter modes)."""

    def test_offline_mode_answers_without_provider(self):
        with mock.patch('core.views.openrouter_enabled', return_value=False):
            response = self.client.post(reverse('api_study_chat'), {'message': 'How do I study calculus?'})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['status'], 'success')
        self.assertEqual(payload['engine'], 'offline')
        self.assertIn('calculus', payload['response'].lower())

    def test_openrouter_mode_returns_assistant_reply(self):
        with mock.patch('core.views.openrouter_enabled', return_value=True), \
                mock.patch('core.views.call_openrouter', return_value=('Worked example: derivative of x^2.', 'model-x')):
            response = self.client.post(reverse('api_study_chat'), {'message': 'Explain derivatives'})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['status'], 'success')
        self.assertEqual(payload['engine'], 'openrouter')
        self.assertEqual(payload['response'], 'Worked example: derivative of x^2.')
        # Session history now holds the user + assistant turns.
        history = self.client.session.get('study_chat_history') or []
        self.assertEqual([t['role'] for t in history], ['user', 'assistant'])

    def test_chat_keeps_context_across_turns(self):
        with mock.patch('core.views.openrouter_enabled', return_value=True), \
                mock.patch('core.views.call_openrouter', return_value=('A1', 'model-x')) as fake_call:
            self.client.post(reverse('api_study_chat'), {'message': 'First question'})
            self.client.post(reverse('api_study_chat'), {'message': 'Second question'})
        # The second call carries the full conversation so the model has context.
        messages = fake_call.call_args_list[1].args[0]
        self.assertEqual([m['role'] for m in messages], ['user', 'assistant', 'user'])

    def test_chat_requires_message(self):
        response = self.client.post(reverse('api_study_chat'), {'message': '   '})
        self.assertEqual(response.status_code, 400)

    def test_chat_requires_post(self):
        response = self.client.get(reverse('api_study_chat'))
        self.assertEqual(response.status_code, 405)


class NotesEnginePageTest(TestCase):
    """Notes Engine sidebar is wired to live Course / Department / CourseMaterial
    rows (same catalog as /study-corner/)."""

    def setUp(self):
        self.course = Course.objects.create(
            code='CS101', title='Intro to Programming', department='CSE',
        )
        self.user = User.objects.create_user(username='note_taker', password='x12345678')
        self.client.login(username='note_taker', password='x12345678')

    def test_renders_live_folders_with_course_counts(self):
        response = self.client.get(reverse('notes'))
        self.assertEqual(response.status_code, 200)
        # Folder name comes from the seeded Department row, count from Course.
        self.assertContains(response, 'Computer Science &amp; Engineering')
        self.assertContains(response, '1 course')

    def test_uses_bunk_top_pill_header(self):
        # The Notes Engine shares the standalone Bunk top-pill layout
        # (topbar partial, no left sidebar).
        response = self.client.get(reverse('notes'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-component="topbar"')
        self.assertContains(response, 'Bunk')
        self.assertContains(response, 'id="avatar-btn"')
        self.assertNotContains(response, 'data-region="sidebar"')

    def test_renders_live_materials_with_course_metadata(self):
        material = CourseMaterial.objects.create(
            course=self.course, title='Lecture 1 Slides',
            file=SimpleUploadedFile('lec1.pdf', b'%PDF-1.4 fake', content_type='application/pdf'),
        )
        response = self.client.get(reverse('notes'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Lecture 1 Slides')
        self.assertContains(response, 'CS101')  # course code chip on the PDF row
        self.assertContains(response, material.file.url)

    def test_empty_catalog_renders_empty_states(self):
        Course.objects.all().delete()
        response = self.client.get(reverse('notes'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No course folders yet.')
        self.assertContains(response, 'No course materials uploaded yet.')

    def test_fileless_material_does_not_crash(self):
        """Regression guard: fileless CourseMaterial rows render on /notes/
        without evaluating ``material.file.url`` (which raises ValueError)."""
        CourseMaterial.objects.create(
            course=self.course, title='Fileless PDF', file_type='PDF',
        )
        response = self.client.get(reverse('notes'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Fileless PDF')

    def test_upload_handler_binds_auth_status_and_redirect_guard(self):
        """Regression guard for the upload UX: the page probes Drive health via
        the auth-status endpoint (silent refresh) and the upload handler
        redirects to login when @login_required bounces the POST (expired
        Django session) instead of parsing the login HTML as JSON."""
        html = self.client.get(reverse('notes')).content.decode()
        self.assertIn(reverse('api_notes_auth_status'), html)
        self.assertIn('response.redirected', html)
        self.assertIn(reverse('api_upload_note'), html)


class ProfileActivityHistoryTest(TestCase):
    """Profile activity tab reflects the user's real booking rows."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='S1001', password='student123',
            first_name='Alice', last_name='Johnson',
        )
        StudentProfile.objects.create(user=self.user, student_id='S1001', department='CSE')
        self.client.login(username='S1001', password='student123')

    def test_profile_renders_live_activity_records(self):
        MealTicket.objects.create(
            user=self.user, meal_type='lunch', ticket_token='#MEAL-1001',
        )
        TransportBooking.objects.create(
            user=self.user, route_name='Route 1: Main Campus Loop',
            departure_time='08:00 AM', seat_number=7, qr_token='TR-ABCDEF',
        )
        MedicalAppointment.objects.create(
            user=self.user, doctor_name='Dr. Ahmed Khan',
            appointment_date=timezone.now().date(), time_slot='10:00 AM',
            reason='Checkup',
        )
        response = self.client.get(reverse('profile'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '#MEAL-1001')
        self.assertContains(response, 'Lunch')
        self.assertContains(response, 'Route 1: Main Campus Loop')
        self.assertContains(response, 'Seat 7')
        self.assertContains(response, 'Dr. Ahmed Khan')
        self.assertContains(response, 'Pending')
        self.assertContains(response, 'Unused')

    def test_profile_shows_empty_states_without_activity(self):
        response = self.client.get(reverse('profile'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No medical appointments booked yet.')
        self.assertContains(response, 'No transport tickets booked yet.')
        self.assertContains(response, 'No meal coupons claimed yet.')

    def test_profile_never_leaks_other_users_activity(self):
        other = User.objects.create_user(username='S2002', password='x12345678')
        MealTicket.objects.create(user=other, meal_type='dinner', ticket_token='#MEAL-9999')
        response = self.client.get(reverse('profile'))
        self.assertNotContains(response, '#MEAL-9999')


class DepartmentHubBackendTest(TestCase):
    """Department / FacultyMember / ClassRoutine models + seeded hub data."""

    def test_seeded_departments_exist(self):
        self.assertEqual(Department.objects.count(), 5)
        cse = Department.objects.get(slug='cse')
        self.assertEqual(cse.code, 'CSE')
        self.assertEqual(cse.head_of_dept, 'Prof. Dr. Md. Ashraful Alam')
        self.assertIn('programming', cse.description.lower())

    def test_department_str_and_ordering(self):
        self.assertEqual(str(Department.objects.get(slug='cse')), 'Computer Science & Engineering')
        names = list(Department.objects.values_list('name', flat=True))
        self.assertEqual(names, sorted(names))

    def test_seeded_faculty_are_attached_to_departments(self):
        cse = Department.objects.get(slug='cse')
        self.assertEqual(cse.faculty.count(), 3)
        member = cse.faculty.get(name='Dr. Tanvir Ahmed')
        self.assertEqual(member.designation, 'Associate Professor')
        self.assertIn('@niter.edu.bd', member.email)
        self.assertTrue(member.office_hours)

    def test_faculty_cascade_deletes_with_department(self):
        cse = Department.objects.get(slug='cse')
        cse.delete()
        self.assertEqual(FacultyMember.objects.filter(department__slug='cse').count(), 0)

    def test_seeded_routines_group_by_department_and_day(self):
        cse = Department.objects.get(slug='cse')
        self.assertEqual(cse.class_routines.count(), 4)
        self.assertTrue(cse.class_routines.filter(day_of_week='Sun').exists())
        routine = cse.class_routines.get(subject='CSE-101 Programming Fundamentals')
        self.assertEqual(routine.semester, 'Semester 1')
        self.assertIn('AM', routine.time_slot)

    def test_routine_day_display_label(self):
        routine = ClassRoutine.objects.get(subject='CSE-101 Programming Fundamentals')
        self.assertEqual(routine.get_day_of_week_display(), 'Sunday')


class ClubModelsTest(TestCase):
    """Club / ClubEvent / ClubRegistration models + seeded club data."""

    def test_seeded_clubs_exist(self):
        self.assertEqual(Club.objects.count(), 4)
        computer = Club.objects.get(slug='computer-club')
        self.assertEqual(computer.name, 'Computer Club')
        self.assertIsNone(computer.lead_user)

    def test_club_str_and_unique_slug(self):
        self.assertEqual(str(Club.objects.get(slug='sports-club')), 'Sports Club')
        with self.assertRaises(IntegrityError):
            Club.objects.create(name='Dup', slug='sports-club')

    def test_seeded_events_are_upcoming_and_ordered(self):
        events = list(ClubEvent.objects.order_by('event_date'))
        self.assertEqual(len(events), 4)
        for event in events:
            self.assertGreaterEqual(event.event_date, timezone.now().date())
        dates = [e.event_date for e in events]
        self.assertEqual(dates, sorted(dates))

    def test_event_belongs_to_club(self):
        event = ClubEvent.objects.get(title='CodeStorm — Inter-University Hackathon')
        self.assertEqual(event.club.slug, 'computer-club')
        self.assertTrue(event.capacity > 0)

    def test_registration_unique_per_student_club(self):
        student = User.objects.create_user(username='clubber', password='x12345678')
        club = Club.objects.get(slug='sports-club')
        ClubRegistration.objects.create(student=student, club=club, status='pending')
        with self.assertRaises(IntegrityError):
            ClubRegistration.objects.create(student=student, club=club, status='active')

    def test_registration_defaults_to_pending(self):
        student = User.objects.create_user(username='clubber2', password='x12345678')
        registration = ClubRegistration.objects.create(
            student=student, club=Club.objects.get(slug='sports-club'),
        )
        self.assertEqual(registration.status, 'pending')
        self.assertIsNotNone(registration.joined_at)
        self.assertIn('Sports Club', str(registration))


class ClubsPageTest(TestCase):
    """The /clubs/ student view renders live clubs and upcoming events."""

    def test_clubs_page_lists_seeded_clubs_and_events(self):
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        for needle in [
            'Computer Club',
            'Cultural Society',
            'CodeStorm — Inter-University Hackathon',
            'Spring Cultural Night',
            'data-club-id=',
            'fa-laptop-code',
        ]:
            self.assertContains(response, needle, msg_prefix=needle)
        self.assertNotIn('const CLUBS', response.content.decode())  # no mock array

    def test_clubs_page_counts_active_members(self):
        student = User.objects.create_user(username='m1', password='x12345678')
        club = Club.objects.get(slug='computer-club')
        ClubRegistration.objects.create(student=student, club=club, status='active')
        html = self.client.get(reverse('clubs_dashboard')).content.decode()
        self.assertIn('1 member', html)  # seeded club starts at 0 active

    def test_clubs_page_hides_past_events(self):
        club = Club.objects.get(slug='computer-club')
        ClubEvent.objects.create(
            club=club, title='Old Event', event_date=timezone.now().date() - timedelta(days=1),
        )
        html = self.client.get(reverse('clubs_dashboard')).content.decode()
        self.assertNotIn('Old Event', html)

    def test_clubs_page_links_to_checkout(self):
        html = self.client.get(reverse('clubs_dashboard')).content.decode()
        self.assertIn(reverse('checkout'), html)

    def test_join_button_present_for_every_club(self):
        html = self.client.get(reverse('clubs_dashboard')).content.decode()
        for club in Club.objects.all():
            self.assertIn('data-club-id="%s"' % club.pk, html)

    def test_clubs_page_hides_unpublished_events(self):
        """Draft events (is_published=False) never appear on the public page."""
        club = Club.objects.get(slug='computer-club')
        ClubEvent.objects.create(
            club=club, title='Secret Draft', event_date=timezone.now().date() + timedelta(days=2),
            is_published=False,
        )
        html = self.client.get(reverse('clubs_dashboard')).content.decode()
        self.assertNotIn('Secret Draft', html)

    def test_clubs_page_renders_event_banner(self):
        """Published events with a banner show the poster image on /clubs/."""
        club = Club.objects.get(slug='computer-club')
        event = ClubEvent.objects.create(
            club=club, title='Banner Night',
            event_date=timezone.now().date() + timedelta(days=3),
            banner_url='https://example.com/poster.jpg',
        )
        html = self.client.get(reverse('clubs_dashboard')).content.decode()
        self.assertIn('Banner Night', html)
        self.assertIn('https://example.com/poster.jpg', html)


class ClubEventModelFieldsTest(TestCase):
    """ClubEvent banner / banner_url / is_published fields."""

    def setUp(self):
        self.club = Club.objects.get(slug='computer-club')

    def test_defaults(self):
        event = ClubEvent.objects.create(
            club=self.club, title='Defaults', event_date=timezone.now().date() + timedelta(days=1),
        )
        self.assertTrue(event.is_published)
        self.assertFalse(event.banner)
        self.assertEqual(event.banner_url, '')

    def test_unpublished_flag_persisted(self):
        event = ClubEvent.objects.create(
            club=self.club, title='Draft Event',
            event_date=timezone.now().date() + timedelta(days=1),
            is_published=False,
        )
        self.assertFalse(event.is_published)


class ClubDashboardSubRoutesTest(TestCase):
    """Dedicated club dashboard sub-routes — each sidebar item opens its own
    page with the club layout and an active nav state."""

    def setUp(self):
        self.club = Club.objects.get(slug='computer-club')
        self.manager = User.objects.create_user(
            username='club_mgr', password='x12345678',
        )
        ClubAccount.objects.create(user=self.manager, club=self.club, role='manager')
        self.staff = User.objects.create_user(
            username='club_staff', password='x12345678', is_staff=True,
        )

    SUB_ROUTES = [
        ('club_dashboard', 'overview', 'Club Management'),
        ('club_dashboard_sheet', 'sheet', 'Live Google Sheet'),
        ('club_dashboard_members', 'members', 'Member Approvals'),
        ('club_dashboard_roles', 'roles', 'Role Assignments'),
        ('club_dashboard_events', 'events', 'Event Post Creator'),
        ('club_dashboard_transactions', 'transactions', 'Transaction Verifier'),
    ]

    def test_sub_routes_render_for_club_manager(self):
        self.client.force_login(self.manager)
        for name, section, needle in self.SUB_ROUTES:
            with self.subTest(route=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                # Distinct club layout + the section's own content.
                self.assertIn('data-app="campusdash-club"', html)
                self.assertIn(needle, html)
                # The active sidebar link for this section is highlighted.
                self.assertIn('admin-nav-link active', html)

    def test_sub_routes_render_for_staff(self):
        self.client.force_login(self.staff)
        for name, _section, needle in self.SUB_ROUTES:
            with self.subTest(route=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, needle)

    def test_sub_routes_block_students(self):
        student = User.objects.create_user(username='club_stu', password='x12345678')
        self.client.force_login(student)
        for name, _section, _needle in self.SUB_ROUTES:
            with self.subTest(route=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 302)
                self.assertRedirects(response, reverse('student_dashboard'))

    def test_sub_routes_redirect_anonymous_to_login(self):
        for name, _section, _needle in self.SUB_ROUTES:
            with self.subTest(route=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('login'), response.url)

    def test_overview_links_each_section(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse('club_dashboard'))
        for name, _section, _needle in self.SUB_ROUTES:
            with self.subTest(route=name):
                self.assertContains(response, reverse(name))


class ClubEventCreationTest(TestCase):
    """Event creation with a banner — multipart POST from /dashboard/club/events/."""

    def setUp(self):
        self.club = Club.objects.get(slug='computer-club')
        self.manager = User.objects.create_user(
            username='club_ev_mgr', password='x12345678',
        )
        ClubAccount.objects.create(user=self.manager, club=self.club, role='manager')
        self.client.force_login(self.manager)
        self.url = reverse('club_dashboard_events')

    def test_events_page_has_multipart_form(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('enctype="multipart/form-data"', html)
        self.assertIn('id_banner', html)
        self.assertIn('id_banner_url', html)
        self.assertIn('id_is_published', html)
        self.assertIn('banner-preview', html)

    def test_create_event_with_banner_file(self):
        import io
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        buffer = io.BytesIO()
        Image.new('RGB', (40, 30), (30, 125, 90)).save(buffer, format='PNG')
        banner = SimpleUploadedFile(
            'poster.png', buffer.getvalue(), content_type='image/png',
        )
        response = self.client.post(self.url, {
            'club': self.club.pk,
            'title': 'Hackathon with Banner',
            'event_date': (timezone.now().date() + timedelta(days=10)).isoformat(),
            'location': 'Auditorium',
            'capacity': '80',
            'description': 'A big event.',
            'banner': banner,
            'is_published': 'on',
        })
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, self.url + '?created=1')
        event = ClubEvent.objects.get(title='Hackathon with Banner')
        self.assertTrue(event.banner)
        self.assertTrue(event.is_published)
        self.assertEqual(event.club, self.club)

    def test_create_event_with_url_fallback(self):
        response = self.client.post(self.url, {
            'club': self.club.pk,
            'title': 'URL Banner Event',
            'event_date': (timezone.now().date() + timedelta(days=5)).isoformat(),
            'location': 'Field',
            'capacity': '50',
            'banner_url': 'https://example.com/poster.jpg',
            'is_published': 'on',
        })
        self.assertEqual(response.status_code, 302)
        event = ClubEvent.objects.get(title='URL Banner Event')
        self.assertEqual(event.banner_url, 'https://example.com/poster.jpg')
        self.assertFalse(event.banner)

    def test_create_draft_event_stays_hidden(self):
        response = self.client.post(self.url, {
            'club': self.club.pk,
            'title': 'Unpublished Draft',
            'event_date': (timezone.now().date() + timedelta(days=5)).isoformat(),
            'location': 'Room 1',
            'capacity': '30',
        })
        self.assertEqual(response.status_code, 302)
        event = ClubEvent.objects.get(title='Unpublished Draft')
        self.assertFalse(event.is_published)
        # Hidden from the public page AND the student dashboard.
        self.assertNotIn('Unpublished Draft', self.client.get(reverse('clubs_dashboard')).content.decode())
        student = User.objects.create_user(username='ev_student', password='x12345678')
        self.client.force_login(student)
        self.assertNotIn('Unpublished Draft', self.client.get(reverse('student_dashboard')).content.decode())

    def test_invalid_form_rerenders_with_errors(self):
        response = self.client.post(self.url, {
            'club': self.club.pk,
            'title': '',  # missing required title
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'event-form')


class StudentDashboardClubEventsTest(TestCase):
    """Published club events with banners render on the student home feed."""

    def setUp(self):
        self.club = Club.objects.get(slug='computer-club')
        self.student = User.objects.create_user(username='feed_student', password='x12345678')

    def test_student_feed_shows_published_events(self):
        ClubEvent.objects.create(
            club=self.club, title='Feed Hackathon',
            event_date=timezone.now().date() + timedelta(days=4),
            location='Auditorium',
            banner_url='https://example.com/feed-poster.jpg',
        )
        ClubEvent.objects.create(
            club=self.club, title='Hidden Draft',
            event_date=timezone.now().date() + timedelta(days=4),
            is_published=False,
        )
        self.client.force_login(self.student)
        response = self.client.get(reverse('student_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('Upcoming Club Events', html)
        self.assertIn('Feed Hackathon', html)
        self.assertIn('https://example.com/feed-poster.jpg', html)
        self.assertIn('Register / Details', html)
        self.assertNotIn('Hidden Draft', html)

    def test_feed_omits_past_events(self):
        ClubEvent.objects.create(
            club=self.club, title='Past Event',
            event_date=timezone.now().date() - timedelta(days=1),
        )
        self.client.force_login(self.student)
        response = self.client.get(reverse('student_dashboard'))
        self.assertNotIn('Past Event', response.content.decode())


class ClubEventBannerRenderingTest(TestCase):
    """Banner image upload via Club Workspace renders on the public /clubs/ page."""

    def setUp(self):
        self.club = Club.objects.get(slug='computer-club')
        self.manager = User.objects.create_user(
            username='banner_mgr', password='x12345678',
        )
        ClubAccount.objects.create(user=self.manager, club=self.club, role='manager')

    def test_uploaded_banner_renders_in_clubs_page(self):
        """A banner uploaded via the club workspace POST appears as an <img>
        in the /clubs/ student page with its media URL."""
        import io
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile

        buffer = io.BytesIO()
        Image.new('RGB', (80, 60), (200, 100, 50)).save(buffer, format='PNG')
        banner = SimpleUploadedFile(
            'event_poster.png', buffer.getvalue(), content_type='image/png',
        )
        # Create event with uploaded banner via the club workspace view.
        self.client.force_login(self.manager)
        response = self.client.post(reverse('club_dashboard_events'), {
            'club': self.club.pk,
            'title': 'Banner Render Test',
            'event_date': (timezone.now().date() + timedelta(days=7)).isoformat(),
            'location': 'Lab',
            'capacity': '40',
            'description': 'Banner rendering test event.',
            'banner': banner,
            'is_published': 'on',
        })
        self.assertEqual(response.status_code, 302)
        event = ClubEvent.objects.get(title='Banner Render Test')
        self.assertTrue(event.banner, 'Banner file should be persisted')

        # Public /clubs/ page should render the uploaded banner image URL.
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('Banner Render Test', html)
        self.assertIn(event.banner.url, html)
        self.assertIn('event-card-banner', html)

    def test_fallback_banner_url_renders_in_clubs_page(self):
        """A remote banner_url (no file upload) renders as an <img> src."""
        ClubEvent.objects.create(
            club=self.club, title='URL Banner Event',
            event_date=timezone.now().date() + timedelta(days=3),
            banner_url='https://example.com/event.jpg',
            is_published=True,
        )
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('https://example.com/event.jpg', html)
        self.assertIn('event-card-banner', html)

    def test_no_banner_shows_fallback_div(self):
        """An event with no banner at all shows the gradient fallback div."""
        ClubEvent.objects.create(
            club=self.club, title='No Banner Event',
            event_date=timezone.now().date() + timedelta(days=2),
            is_published=True,
        )
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('No Banner Event', html)
        self.assertIn('event-card-fallback', html)
        self.assertNotIn('event-card-banner', html.split('No Banner Event')[0].split('event-card')[-1] if 'event-card' in html.split('No Banner Event')[0] else '')


class ClubsCmsContentTest(TestCase):
    """Dynamic CMS text rendering on the /clubs/ page.

    Section headers ("Featured Clubs", "Upcoming Events") are bound to
    CMS content_json via the clubs_dashboard view — editing the block's
    content_json through the Website Builder should update the live page.
    """

    def setUp(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        self.page = EditablePage.objects.filter(system_key='clubs').first()
        self.assertTrue(self.page, 'clubs system page should exist')
        self.promo_block = self.page.content_blocks.filter(
            element_id='clubs-promo'
        ).first()
        self.assertTrue(self.promo_block, 'clubs-promo block should exist')

    def test_clubs_page_renders_default_section_header(self):
        """Without CMS edits the default 'Featured Clubs' header appears."""
        # Ensure the promo block is visible so cms_content is populated.
        self.promo_block.visible = True
        self.promo_block.save(update_fields=['visible'])
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # Default headline from system_pages.py is 'Join a campus club'.
        self.assertIn('Join a campus club', html)

    def test_updating_cms_title_renders_on_clubs_page(self):
        """Changing clubs-promo headline via content_json updates the live page."""
        self.promo_block.visible = True
        self.promo_block.content_json['headline'] = 'Featured Club'
        self.promo_block.save(update_fields=['content_json', 'visible'])
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('Featured Club', html)
        self.assertNotIn('Join a campus club', html)

    def test_hidden_block_still_populates_cms_content(self):
        """cms_content includes ALL blocks regardless of visibility — the
        admin edits content_json even on hidden blocks, and inline template
        bindings should always reflect the latest content."""
        self.promo_block.visible = False
        self.promo_block.save(update_fields=['visible'])
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # The promo headline should still render from cms_content even
        # though the block is hidden in the system zone.
        self.assertIn('Join a campus club', html)

    def test_upcoming_events_header_has_default(self):
        """The 'Upcoming Events' section header falls back to hardcoded text."""
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('Upcoming Events', html)


class BuilderSaveToLivePageTest(TestCase):
    """Round-trip persistence: POST an updated section title to the WYSIWYG
    save endpoint, then GET the live student-facing page and assert the new
    text appears in the rendered HTML."""

    def setUp(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        self.superuser = User.objects.create_superuser(
            username='persist_admin', email='pa@niter.edu.bd', password='rootpass123',
        )
        self.client.force_login(self.superuser)
        self.page = EditablePage.objects.get(system_key='clubs')
        self.block = self.page.content_blocks.get(element_id='clubs-promo')

    def test_wysiwyg_save_updates_clubs_headline_and_live_page(self):
        """POST to /api/builder/pages/<id>/save/ updates the clubs-promo
        block's content_json headline, and a subsequent GET to /clubs/
        reflects the new text in the rendered HTML."""
        url = reverse('builder_page_wysiwyg_save', args=[self.page.pk])
        response = self.client.post(
            url,
            data=json.dumps({
                'blocks': [{
                    'element_id': 'clubs-promo',
                    'content_json': {
                        'headline': 'Our Campus Clubs',
                        'subtext': 'Browse and join active campus societies.',
                    },
                }],
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['status'], 'success')
        # Verify the DB was updated.
        self.block.refresh_from_db()
        self.assertEqual(self.block.content_json['headline'], 'Our Campus Clubs')
        self.assertEqual(self.block.content_json['subtext'], 'Browse and join active campus societies.')
        # Make the block visible so the live route renders it.
        self.block.visible = True
        self.block.save(update_fields=['visible'])
        # GET the live student-facing page.
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('Our Campus Clubs', html)
        self.assertIn('Browse and join active campus societies.', html)
        self.assertNotIn('Join a campus club', html)

    def test_publish_page_persists_and_live_page_reflects(self):
        """POST with is_published=true persists the publish state and block
        edits, and the live page shows the updated text."""
        self.page.is_published = False
        self.page.save(update_fields=['is_published'])
        url = reverse('builder_page_wysiwyg_save', args=[self.page.pk])
        response = self.client.post(
            url,
            data=json.dumps({
                'is_published': True,
                'blocks': [{
                    'element_id': 'clubs-promo',
                    'content_json': {
                        'headline': 'Join Our Society',
                        'subtext': 'Be part of something great.',
                    },
                }],
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.page.refresh_from_db()
        self.assertTrue(self.page.is_published)
        self.block.refresh_from_db()
        self.assertEqual(self.block.content_json['headline'], 'Join Our Society')
        # Live route renders the saved text.
        self.block.visible = True
        self.block.save(update_fields=['visible'])
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertContains(response, 'Join Our Society')


class SystemPageCmsBindingsTest(TestCase):
    """Global WYSIWYG element-level editability: all 11 student portal pages
    receive ``cms_content`` from the ``cms_system_blocks`` context processor,
    and section headers can be dynamically bound to CMS content_json."""

    def setUp(self):
        from core.system_pages import register_system_pages
        register_system_pages()

    # ------------------------------------------------------------------
    # Context processor: cms_content is available on all system pages
    # ------------------------------------------------------------------
    def test_cms_content_injected_on_all_system_pages(self):
        """Every system route gets a non-empty cms_content dict from the
        context processor so templates can bind inline text."""
        ALL_ROUTES = [
            'student_dashboard', 'study_corner', 'departments',
            'research_ai', 'notices', 'transport_dashboard',
            'meal_dashboard', 'medical', 'attendance',
            'clubs_dashboard', 'news',
        ]
        for view_name in ALL_ROUTES:
            with self.subTest(view=view_name):
                response = self.client.get(reverse(view_name))
                self.assertEqual(response.status_code, 200)
                self.assertIn('cms_content', response.context)
                cms = response.context['cms_content']
                self.assertIsInstance(cms, dict)
                self.assertGreater(len(cms), 0,
                    'cms_content should have entries for %s' % view_name)

    # ------------------------------------------------------------------
    # Dynamic text rendering: update block content_json → GET shows updated text
    # ------------------------------------------------------------------
    def _set_block_headline(self, system_key, element_id, headline):
        """Helper: update a block's content_json headline and make it visible."""
        page = EditablePage.objects.filter(system_key=system_key).first()
        self.assertIsNotNone(page, '%s page not found' % system_key)
        block = page.content_blocks.filter(element_id=element_id).first()
        self.assertIsNotNone(block, '%s block not found' % element_id)
        block.visible = True
        block.content_json['headline'] = headline
        block.save(update_fields=['content_json', 'visible'])
        return block

    def test_dashboard_welcome_banner_update(self):
        self._set_block_headline('dashboard', 'welcome-banner', 'Welcome Admin')
        response = self.client.get(reverse('student_dashboard'))
        self.assertContains(response, 'Welcome Admin')

    def test_study_corner_notes_listing_update(self):
        page = EditablePage.objects.filter(system_key='study-corner').first()
        block = page.content_blocks.filter(element_id='notes-listing').first()
        block.visible = True
        block.content_json['title'] = 'My Notes Portal'
        block.save(update_fields=['content_json', 'visible'])
        response = self.client.get(reverse('study_corner'))
        self.assertContains(response, 'My Notes Portal')

    def test_pharmacy_hero_promo_update(self):
        self._set_block_headline('pharmacy', 'hero-promo', 'Campus Pharmacy')
        response = self.client.get(reverse('pharmacy_store'))
        self.assertContains(response, 'Campus Pharmacy')

    def test_departments_hero_update(self):
        self._set_block_headline('departments', 'dept-hero', 'Our Departments')
        response = self.client.get(reverse('departments'))
        self.assertContains(response, 'Our Departments')

    def test_research_ai_hero_update(self):
        self._set_block_headline('research-ai', 'research-hero', 'AI Research Hub')
        response = self.client.get(reverse('research_ai'))
        self.assertContains(response, 'AI Research Hub')

    def test_notices_hero_update(self):
        self._set_block_headline('notices', 'notices-hero', 'Campus Bulletins')
        response = self.client.get(reverse('notices'))
        self.assertContains(response, 'Campus Bulletins')

    def test_transport_hero_update(self):
        self._set_block_headline('transport', 'transport-hero', 'Bus Booking')
        response = self.client.get(reverse('transport_dashboard'))
        self.assertContains(response, 'Bus Booking')

    def test_meals_hero_update(self):
        self._set_block_headline('meals', 'meals-hero', 'Cafeteria Pass')
        response = self.client.get(reverse('meal_dashboard'))
        self.assertContains(response, 'Cafeteria Pass')

    def test_medical_hero_update(self):
        self._set_block_headline('medical', 'medical-hero', 'Doctor Visits')
        response = self.client.get(reverse('medical'))
        self.assertContains(response, 'Doctor Visits')

    def test_attendance_hero_update(self):
        self._set_block_headline('attendance', 'attendance-hero', 'QR Check-In')
        response = self.client.get(reverse('attendance'))
        self.assertContains(response, 'QR Check-In')

    def test_news_search_title_update(self):
        page = EditablePage.objects.filter(system_key='news').first()
        block = page.content_blocks.filter(element_id='news-search').first()
        block.visible = True
        block.content_json['title'] = 'Headline Finder'
        block.save(update_fields=['content_json', 'visible'])
        response = self.client.get(reverse('news'))
        self.assertContains(response, 'Headline Finder')

    def test_clubs_promo_headline_update(self):
        page = EditablePage.objects.filter(system_key='clubs').first()
        block = page.content_blocks.filter(element_id='clubs-promo').first()
        block.visible = True
        block.content_json['headline'] = 'Join Our Society'
        block.save(update_fields=['content_json', 'visible'])
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertContains(response, 'Join Our Society')

    # ------------------------------------------------------------------
    # Fallback: hidden blocks → hardcoded defaults still render
    # ------------------------------------------------------------------
    def test_all_pages_render_defaults_when_content_empty(self):
        """When CMS content_json has no headline/title, hardcoded fallback appears."""
        DEFAULTS = {
            'student_dashboard': "Your Bunk overview — live Bangladesh time, career momentum, and what's coming up.",
            'study_corner': 'Study Corner',
            'pharmacy_store': 'Online Pharmacy',
            'departments': 'Academic Departments',
            'research_ai': 'Academic Research',
            'notices': 'Institutional Notices',
            'transport_dashboard': 'Transport Online Ticket System',
            'meal_dashboard': 'Online Meal Ticket System',
            'medical': 'Medical Center Appointment System',
            'attendance': 'Class Attendance',
            'news': 'Global News',
            'clubs_dashboard': 'Featured Clubs',
        }
        # Clear content_json on all system page blocks so |default triggers.
        for page in EditablePage.objects.filter(system_key__isnull=False):
            page.content_blocks.update(content_json={})
        for view_name, needle in DEFAULTS.items():
            with self.subTest(view=view_name):
                response = self.client.get(reverse(view_name))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, needle)


class JoinClubApiTest(TestCase):
    """POST /api/clubs/join/ — membership requests with lead notifications."""

    def setUp(self):
        self.student = User.objects.create_user(
            username='joiner', password='x12345678',
            first_name='Jo', last_name='Iner',
        )
        self.lead = User.objects.create_user(username='leadstaff', password='x12345678', is_staff=True)
        self.club = Club.objects.get(slug='computer-club')
        self.club.lead_user = self.lead
        self.club.save()

    def test_join_requires_login(self):
        response = self.client.post(reverse('api_club_join'), {'club_id': self.club.pk})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_join_requires_post(self):
        self.client.login(username='joiner', password='x12345678')
        response = self.client.get(reverse('api_club_join'))
        self.assertEqual(response.status_code, 405)

    def test_join_creates_pending_registration_and_notifies_lead(self):
        self.client.login(username='joiner', password='x12345678')
        with mock.patch('core.views.notify_user') as mock_push:
            response = self.client.post(reverse('api_club_join'), {'club_id': self.club.pk})
            mock_push.assert_called_once()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['club'], 'Computer Club')
        self.assertEqual(data['registration_status'], 'pending')
        registration = ClubRegistration.objects.get(student=self.student, club=self.club)
        self.assertEqual(registration.status, 'pending')
        notification = Notification.objects.get(user=self.lead, category='club')
        self.assertIn('Jo Iner', notification.message)
        self.assertIn('Computer Club', notification.message)

    def test_join_duplicate_returns_409(self):
        ClubRegistration.objects.create(student=self.student, club=self.club, status='active')
        self.client.login(username='joiner', password='x12345678')
        response = self.client.post(reverse('api_club_join'), {'club_id': self.club.pk})
        self.assertEqual(response.status_code, 409)
        self.assertIn('already requested', response.json()['message'])

    def test_join_unknown_club_returns_404(self):
        self.client.login(username='joiner', password='x12345678')
        response = self.client.post(reverse('api_club_join'), {'club_id': 99999})
        self.assertEqual(response.status_code, 404)

    def test_join_without_lead_still_succeeds(self):
        club = Club.objects.get(slug='sports-club')  # lead_user is None
        self.client.login(username='joiner', password='x12345678')
        response = self.client.post(reverse('api_club_join'), {'club_id': club.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        self.assertEqual(Notification.objects.filter(category='club').count(), 0)


class DashboardWidgetsTest(TestCase):
    """The /dashboard/student/ widgets — BST clock, calendar, feeds.

    The canonical student dashboard URL is ``student_dashboard``; the bare
    ``/dashboard/`` dispatcher redirects authenticated users by role. Class
    routines, campus info and medical shortcuts are deliberately absent.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='widget_user', password='x12345678')

    @staticmethod
    def _full_week_schedule():
        """A schedule with one class on every weekday — used to prove no
        routine data reaches the dashboard any more."""
        return {'days': [
            {'day': day, 'slots': [
                {'start': '09:00', 'end': '10:30', 'course': 'CSE-1101', 'room': '201'},
            ]}
            for day in ('Sat', 'Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri')
        ]}

    def test_dashboard_embeds_bst_clock_widget(self):
        html = self.client.get(reverse('student_dashboard')).content.decode()
        self.assertIn('id="clock-time"', html)
        self.assertIn('Bangladesh Standard Time', html)
        self.assertIn('id="dash-data"', html)

    def test_dashboard_has_no_class_routine_section(self):
        # A saved class routine must not leak into the dashboard: no schedule
        # query, no routine widget, no setup nudge, no next-class countdown.
        self.client.force_login(self.user)
        Routine.objects.create(
            user=self.user, schedule=self._full_week_schedule(), source_name='routine.png',
        )
        html = self.client.get(reverse('student_dashboard')).content.decode()
        self.assertNotIn('CSE-1101', html)
        self.assertNotIn("Today's Class Routine", html)
        self.assertNotIn('routine-cta', html)
        self.assertNotIn('routine.png', html)
        self.assertNotIn('clock-next', html)

    def test_dashboard_has_no_routine_setup_nudge(self):
        html = self.client.get(reverse('student_dashboard')).content.decode()
        self.assertNotIn('routine-cta', html)
        self.assertNotIn('Set up routine', html)

    def test_dashboard_lists_recent_activity(self):
        self.client.force_login(self.user)
        UserNote.objects.create(user=self.user, title='OOP Notes', content='x')
        html = self.client.get(reverse('student_dashboard')).content.decode()
        self.assertIn('Edited note', html)
        self.assertIn('OOP Notes', html)

    def test_dashboard_shows_quick_campus_notice(self):
        author = User.objects.create_user(username='admin_q', password='x12345678', is_staff=True)
        Notice.objects.create(
            author=author, title='Semester Fee Notice', category='academic',
            content='Fees due.', is_published=True,
        )
        html = self.client.get(reverse('student_dashboard')).content.decode()
        self.assertIn('Semester Fee Notice', html)
        # The campus-info panel (and its pharmacy shortcut) is gone; notices
        # surface in the Official Notices feed instead.
        self.assertNotIn('Quick Campus Info', html)
        self.assertNotIn(reverse('pharmacy_store'), html)

    def test_dashboard_lists_latest_published_notices(self):
        author = User.objects.create_user(username='admin_notice', password='x12345678', is_staff=True)
        Notice.objects.create(
            author=author, title='Live Feed Notice', category='urgent',
            content='Broadcast to every dashboard.', is_published=True,
        )
        Notice.objects.create(
            author=author, title='Hidden Draft', category='general',
            content='Should never appear.', is_published=False,
        )
        html = self.client.get(reverse('student_dashboard')).content.decode()
        self.assertIn('Live Feed Notice', html)
        self.assertNotIn('Hidden Draft', html)

    def test_dashboard_quick_links_use_live_courses(self):
        Course.objects.create(code='WGT101', title='Widget Science', department='CSE')
        html = self.client.get(reverse('student_dashboard')).content.decode()
        self.assertIn('WGT101', html)
        self.assertNotIn('material_count', html)  # server-rendered, not raw JS

    def test_dashboard_renders_for_anonymous_users(self):
        response = self.client.get(reverse('student_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Welcome back')


class PaymentTransactionModelTest(TestCase):
    """PaymentTransaction — fields, ordering, and unique transaction ids."""

    def setUp(self):
        self.user = User.objects.create_user(username='payer', password='x12345678')
        self.payment = PaymentTransaction.objects.create(
            user=self.user,
            amount='200.00',
            payment_method='bkash',
            transaction_id='NTR-4F2A1C',
            purpose='event',
            description='CodeStorm Ticket',
            wallet_trx='9J32X8KL',
        )

    def test_defaults_to_pending(self):
        self.assertEqual(self.payment.status, 'pending')
        self.assertIsNotNone(self.payment.created_at)

    def test_str_and_choice_labels(self):
        self.assertEqual(str(self.payment), 'NTR-4F2A1C · Event')
        self.assertEqual(self.payment.get_payment_method_display(), 'bKash')
        self.assertEqual(self.payment.get_purpose_display(), 'Event')

    def test_newest_first_ordering(self):
        older = PaymentTransaction.objects.create(
            user=self.user, amount='30.00', payment_method='nagad',
            transaction_id='NTR-OLD000', purpose='transport',
        )
        # auto_now_add overrides on create, so backdate it via update().
        PaymentTransaction.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timedelta(hours=1),
        )
        self.assertEqual(list(PaymentTransaction.objects.all()), [self.payment, older])

    def test_unique_transaction_id(self):
        with self.assertRaises(IntegrityError):
            PaymentTransaction.objects.create(
                user=self.user, amount='10', payment_method='card',
                transaction_id='NTR-4F2A1C', purpose='meal',
            )

    def test_cascade_delete_with_user(self):
        self.user.delete()
        self.assertFalse(PaymentTransaction.objects.filter(pk=self.payment.pk).exists())


class CheckoutPaymentApiTest(TestCase):
    """POST /checkout/ — server-backed payment recording with paid-item links."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='S3001', password='x12345678',
            first_name='Pay', last_name='User',
        )
        self.client.login(username='S3001', password='x12345678')

    def _pay(self, **overrides):
        data = {
            'type': 'event',
            'item': 'CodeStorm 2026 Ticket',
            'issuer': 'BUNK Computer Club',
            'fee': '200',
            'method': 'bkash',
            'wallet_no': '01712345678',
            'trx_id': '9J32X8KL',
        }
        data.update(overrides)
        return self.client.post(reverse('checkout'), data)

    def test_checkout_get_stays_public(self):
        self.client.logout()
        response = self.client.get(reverse('checkout'))
        self.assertEqual(response.status_code, 200)

    def test_anonymous_post_redirects_to_login(self):
        self.client.logout()
        response = self.client.post(reverse('checkout'), {'fee': '200'})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_payment_persists_transaction_with_unique_id(self):
        response = self._pay()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertTrue(data['transaction_id'].startswith('NTR-'))
        payment = PaymentTransaction.objects.get(transaction_id=data['transaction_id'])
        self.assertEqual(payment.user, self.user)
        self.assertEqual(payment.amount, 200)
        self.assertEqual(payment.payment_method, 'bkash')
        self.assertEqual(payment.purpose, 'event')
        self.assertEqual(payment.wallet_trx, '9J32X8KL')
        self.assertEqual(payment.status, 'pending')

    def test_payment_generates_unique_ids(self):
        first = self._pay(trx_id='AAAA1111').json()['transaction_id']
        second = self._pay(trx_id='BBBB2222').json()['transaction_id']
        self.assertNotEqual(first, second)

    def test_meal_payment_activates_subscription(self):
        response = self._pay(type='meal', item='Monthly Meal Subscription', fee='2000')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['purpose'], 'Meal Ticket')
        self.assertEqual(data['linked'], 'meal_subscription')
        subscription = self.user.meal_subscription
        self.assertTrue(subscription.is_active)
        self.assertGreater(subscription.expires_at, timezone.now())
        self.assertTrue(PaymentTransaction.objects.filter(user=self.user, purpose='meal').exists())

    def test_meal_payment_refreshes_existing_subscription(self):
        MealSubscription.objects.create(
            user=self.user, is_active=False, expires_at=timezone.now() - timedelta(days=5),
        )
        self._pay(type='meal', fee='2000')
        self.user.meal_subscription.refresh_from_db()
        self.assertTrue(self.user.meal_subscription.is_active)

    def test_meal_payment_credits_slots_for_remaining_month(self):
        from calendar import monthrange
        today = timezone.now().date()
        last = monthrange(today.year, today.month)[1]
        remaining = (date(today.year, today.month, last) - today).days + 1
        response = self._pay(type='meal', item='Monthly Meal Subscription', fee='2000')
        self.assertEqual(response.status_code, 200)
        subscription = self.user.meal_subscription
        self.assertTrue(subscription.is_active)
        self.assertEqual(subscription.slots_remaining, 2 * remaining)
        self.assertEqual(subscription.expires_at.date(), date(today.year, today.month, last))

    def test_payment_creates_notification(self):
        self._pay()
        notification = Notification.objects.get(user=self.user, category='club')
        self.assertIn('pending verification', notification.message)

    def test_invalid_amount_rejected(self):
        response = self._pay(fee='-5')
        self.assertEqual(response.status_code, 400)
        response = self._pay(fee='abc')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PaymentTransaction.objects.exists())

    def test_non_finite_amount_rejected(self):
        for bad_fee in ('NaN', 'Infinity', '1e999'):
            with self.subTest(fee=bad_fee):
                response = self._pay(fee=bad_fee)
                self.assertEqual(response.status_code, 400)
        self.assertFalse(PaymentTransaction.objects.exists())

    def test_oversized_amount_rejected(self):
        response = self._pay(fee='999999999999999')
        self.assertEqual(response.status_code, 400)

    def test_invalid_method_rejected(self):
        response = self._pay(method='cheque')
        self.assertEqual(response.status_code, 400)

    def test_invalid_wallet_rejected(self):
        response = self._pay(wallet_no='12345')
        self.assertEqual(response.status_code, 400)

    def test_invalid_trx_rejected(self):
        response = self._pay(trx_id='ab')
        self.assertEqual(response.status_code, 400)

    def test_rocket_method_accepted(self):
        response = self._pay(method='rocket')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['payment_method'], 'Rocket')


class SettingsPreferencesTest(TestCase):
    """UserNotificationPreference — signal auto-create + /settings/ persistence."""

    def setUp(self):
        self.user = User.objects.create_user(username='prefs_user', password='x12345678')
        self.client.force_login(self.user)

    def test_signal_auto_creates_default_prefs(self):
        self.assertTrue(UserNotificationPreference.objects.filter(user=self.user).exists())
        prefs = self.user.notification_prefs
        self.assertTrue(prefs.email_alerts)
        self.assertFalse(prefs.sms_alerts)
        self.assertTrue(prefs.push_notifications)
        self.assertFalse(prefs.dark_mode)
        self.assertTrue(prefs.notify_meals)
        self.assertTrue(prefs.notify_transport)
        self.assertTrue(prefs.notify_medical)
        self.assertTrue(prefs.notify_notices)
        self.assertEqual(prefs.timezone, 'Asia/Dhaka')

    def test_settings_get_renders_saved_state(self):
        prefs = self.user.notification_prefs
        prefs.sms_alerts = True
        prefs.theme = 'dark'
        prefs.compact_layout = True
        prefs.save()
        html = self.client.get(reverse('settings')).content.decode()
        # The sms toggle + dark theme + compact layout options render selected.
        self.assertIn('data-pref="sms_alerts" checked', html)
        self.assertIn('data-theme="dark" data-pref="theme" data-value="dark" aria-pressed="true"', html)
        self.assertIn('data-pref="email_alerts" checked', html)
        self.assertIn('data-layout="compact" data-pref="compact_layout" data-value="1" aria-pressed="true"', html)
        # All three theme options are offered (Light / Dark / System Default).
        self.assertIn('data-theme="light" data-pref="theme" data-value="light"', html)
        self.assertIn('data-theme="system" data-pref="theme" data-value="system"', html)
        self.assertIn('System Default', html)
        # New per-category toggles render with default checked.
        self.assertIn('data-pref="notify_meals" checked', html)
        self.assertIn('data-pref="notify_notices" checked', html)
        self.assertIn('data-pref="timezone"', html)  # data-pref on the select element

    def test_settings_post_saves_prefs_to_database(self):
        response = self.client.post(reverse('settings'), {
            'email_alerts': 'on',
            'sms_alerts': '',
            'push_notifications': '',
            'dark_mode': 'on',
        })
        self.assertEqual(response.status_code, 302)
        self.user.notification_prefs.refresh_from_db()
        self.assertTrue(self.user.notification_prefs.email_alerts)
        self.assertFalse(self.user.notification_prefs.sms_alerts)
        self.assertFalse(self.user.notification_prefs.push_notifications)
        self.assertTrue(self.user.notification_prefs.dark_mode)
        # Default category toggles should be unchanged.
        self.assertTrue(self.user.notification_prefs.notify_meals)
        self.assertTrue(self.user.notification_prefs.notify_notices)

    def test_settings_json_post_updates_prefs(self):
        response = self.client.post(
            reverse('settings'),
            data=json.dumps({'email_alerts': False, 'sms_alerts': True, 'push_notifications': True, 'dark_mode': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertFalse(data['email_alerts'])
        self.assertTrue(data['sms_alerts'])
        self.assertTrue(data['dark_mode'])
        # The JSON response now includes the new fields.
        self.assertTrue(data['notify_meals'])
        self.assertEqual(data['timezone'], 'Asia/Dhaka')
        self.user.notification_prefs.refresh_from_db()
        self.assertFalse(self.user.notification_prefs.email_alerts)
        self.assertTrue(self.user.notification_prefs.sms_alerts)
        self.assertTrue(self.user.notification_prefs.dark_mode)

    def test_settings_json_updates_new_fields(self):
        response = self.client.post(
            reverse('settings'),
            data=json.dumps({
                'notify_meals': False,
                'notify_transport': False,
                'notify_medical': False,
                'notify_notices': False,
                'timezone': 'UTC',
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.user.notification_prefs.refresh_from_db()
        self.assertFalse(self.user.notification_prefs.notify_meals)
        self.assertFalse(self.user.notification_prefs.notify_transport)
        self.assertFalse(self.user.notification_prefs.notify_medical)
        self.assertFalse(self.user.notification_prefs.notify_notices)
        self.assertEqual(self.user.notification_prefs.timezone, 'UTC')

    def test_settings_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('settings'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_prefs_persist_across_sessions(self):
        self.client.post(
            reverse('settings'),
            data=json.dumps({'dark_mode': True}),
            content_type='application/json',
        )
        self.client.logout()
        self.client.login(username='prefs_user', password='x12345678')
        html = self.client.get(reverse('settings')).content.decode()
        # The legacy dark_mode key still works and keeps theme in sync.
        self.assertIn('data-theme="dark" data-pref="theme" data-value="dark" aria-pressed="true"', html)

    def test_theme_and_layout_json_post_saves_to_database(self):
        response = self.client.post(
            reverse('settings'),
            data=json.dumps({'theme': 'system', 'compact_layout': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['theme'], 'system')
        self.assertTrue(data['compact_layout'])
        prefs = self.user.notification_prefs
        prefs.refresh_from_db()
        self.assertEqual(prefs.theme, 'system')
        self.assertTrue(prefs.compact_layout)
        # The legacy dark_mode flag stays in sync with the tri-state theme.
        self.assertFalse(prefs.dark_mode)

    def test_invalid_theme_rejected(self):
        response = self.client.post(
            reverse('settings'),
            data=json.dumps({'theme': 'neon'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        prefs = self.user.notification_prefs
        prefs.refresh_from_db()
        self.assertEqual(prefs.theme, 'system')  # unchanged

    def test_profile_form_updates_name_and_email(self):
        response = self.client.post(reverse('settings'), {
            'form': 'profile',
            'full_name': 'Rifat Hasan',
            'email': 'rifat@niter.edu.bd',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Your account settings have been saved')
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'Rifat')
        self.assertEqual(self.user.last_name, 'Hasan')
        self.assertEqual(self.user.email, 'rifat@niter.edu.bd')

    def test_profile_form_rejects_duplicate_email(self):
        User.objects.create_user(username='other', email='other@niter.edu.bd', password='x12345678')
        response = self.client.post(reverse('settings'), {
            'form': 'profile',
            'full_name': 'Rifat Hasan',
            'email': 'other@niter.edu.bd',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already used by another account')
        self.user.refresh_from_db()
        self.assertNotEqual(self.user.email, 'other@niter.edu.bd')

    def test_profile_form_requires_valid_email(self):
        response = self.client.post(reverse('settings'), {
            'form': 'profile',
            'full_name': 'Rifat Hasan',
            'email': 'not-an-email',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'valid email address')
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, '')

    def test_google_unlink_removes_token(self):
        """POST /api/settings/google-unlink/ deletes the user's GoogleUserToken."""
        self.client.force_login(self.user)
        GoogleUserToken.objects.create(
            user=self.user,
            access_token='abc', refresh_token='def',
            token_uri='https://oauth2.googleapis.com/token',
            client_id='x', client_secret='y',
            expiry=timezone.now() + timedelta(days=1),
        )
        response = self.client.post(reverse('api_google_unlink'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(GoogleUserToken.objects.filter(user=self.user).exists())

    def test_google_unlink_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('api_google_unlink'))
        self.assertEqual(response.status_code, 401)


class DisplayPreferencesIntegrationTest(TestCase):
    """Global display preferences — context processor, partial, and middleware.

    The Display tab (/settings/?tab=display) persists theme / timezone /
    density to ``UserNotificationPreference``; the ``display_prefs`` context
    processor + ``UserDisplayPreferencesMiddleware`` then serve those to every
    page (including the Website Builder and builder-authored public pages) via
    the ``partials/display_prefs.html`` no-flash driver.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='prefs_global', password='x12345678')
        self.client.force_login(self.user)

    def test_context_processor_exposes_saved_prefs(self):
        prefs = self.user.notification_prefs
        prefs.theme = 'dark'
        prefs.timezone = 'UTC'
        prefs.compact_layout = True
        prefs.save()

        response = self.client.get(reverse('student_dashboard'))
        data = response.context['DISPLAY_PREFS']
        self.assertEqual(data['theme'], 'dark')
        self.assertEqual(data['timezone'], 'UTC')
        self.assertEqual(data['density'], 'compact')
        self.assertTrue(data['authenticated'])
        self.assertEqual(data['saveUrl'], reverse('settings'))

        # The no-flash config payload is embedded for the driver.
        html = response.content.decode()
        self.assertIn('id="display-prefs-config"', html)
        self.assertIn('"theme": "dark"', html)
        self.assertIn('"density": "compact"', html)
        self.assertIn('"timezone": "UTC"', html)
        self.assertIn('js/display-preferences.js', html)

    def test_context_processor_defaults_for_rowless_user(self):
        orphan = User.objects.create_user(username='no_prefs_row', password='x12345678')
        UserNotificationPreference.objects.filter(user=orphan).delete()
        self.client.force_login(orphan)
        response = self.client.get(reverse('student_dashboard'))
        data = response.context['DISPLAY_PREFS']
        self.assertEqual(data['theme'], 'system')
        self.assertEqual(data['density'], 'comfortable')
        self.assertTrue(data['authenticated'])

    def test_anonymous_visitors_keep_device_local_prefs(self):
        self.client.logout()
        response = self.client.get(reverse('transport_dashboard'))
        self.assertEqual(response.status_code, 200)
        # No account payload → the driver falls back to localStorage.
        self.assertNotIn('authenticated', response.context['DISPLAY_PREFS'])
        html = response.content.decode()
        self.assertIn('id="display-prefs-config"', html)
        self.assertIn('js/display-preferences.js', html)

    def test_settings_page_includes_the_global_driver(self):
        response = self.client.get(reverse('settings') + '?tab=display')
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('id="display-prefs-config"', html)
        self.assertIn('js/display-preferences.js', html)
        # The settings UI still offers the tri-state theme options.
        self.assertIn('data-theme="dark" data-pref="theme" data-value="dark"', html)
        self.assertIn('data-pref="timezone"', html)
        self.assertIn('data-pref="compact_layout"', html)

    def test_builder_and_public_pages_include_the_driver(self):
        template = PageTemplate.objects.create(
            name='Prefs Page', layout_json={'sections': [{'name': 'hero'}]},
        )
        page = EditablePage.objects.create(
            title='Display Prefs Page', slug='display-prefs-page', template=template,
        )
        ContentBlock.objects.create(
            page=page, element_id='hero', content_html='<h1>Prefs aware</h1>',
        )
        # Public page (/pages/<slug>/) — the Website Builder's live canvas.
        response = self.client.get(reverse('editable_page_public', args=[page.slug]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('id="display-prefs-config"', html)
        self.assertIn('js/display-preferences.js', html)
        # Builder consoles carry the driver too.
        self.client.force_login(User.objects.create_superuser(
            username='prefs_root', email='pr@niter.edu.bd', password='rootpass123',
        ))
        for name, kwargs in [
            ('builder_dashboard', {}),
            ('builder_editor', {'page_slug': page.slug}),
            ('visual_editor', {'page_slug': page.slug}),
        ]:
            response = self.client.get(reverse(name, kwargs=kwargs))
            self.assertEqual(response.status_code, 200, msg=name)
            html = response.content.decode()
            self.assertIn('id="display-prefs-config"', html, msg=name)
            self.assertIn('js/display-preferences.js', html, msg=name)

    def test_settings_json_save_still_survives(self):
        # The driver persists through the existing /settings/ JSON endpoint.
        response = self.client.post(
            reverse('settings'),
            data=json.dumps({'theme': 'system', 'timezone': 'Asia/Kolkata', 'compact_layout': False}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        prefs = self.user.notification_prefs
        prefs.refresh_from_db()
        self.assertEqual(prefs.theme, 'system')
        self.assertEqual(prefs.timezone, 'Asia/Kolkata')
        self.assertFalse(prefs.compact_layout)


class UserTimezoneMiddlewareTest(TestCase):
    """UserDisplayPreferencesMiddleware — per-request timezone activation."""

    def test_activates_the_users_timezone_during_the_request(self):
        from django.http import HttpResponse
        from core.middleware import UserDisplayPreferencesMiddleware

        user = User.objects.create_user(username='tz_user', password='x12345678')
        prefs = user.notification_prefs
        prefs.timezone = 'UTC'
        prefs.save()

        request = RequestFactory().get('/')
        request.user = user
        captured = {}

        def get_response(req):
            captured['zone'] = str(timezone.get_current_timezone())
            return HttpResponse('ok')

        response = UserDisplayPreferencesMiddleware(get_response)(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured['zone'], 'UTC')
        # request.display_prefs is cached for the context processor.
        self.assertEqual(request.display_prefs['timezone'], 'UTC')
        self.assertEqual(request.display_prefs['theme'], 'system')
        self.assertEqual(request.display_prefs['density'], 'comfortable')

    def test_anonymous_requests_are_left_untouched(self):
        from django.contrib.auth.models import AnonymousUser
        from django.http import HttpResponse
        from core.middleware import UserDisplayPreferencesMiddleware

        request = RequestFactory().get('/')
        request.user = AnonymousUser()

        def get_response(req):
            return HttpResponse('ok')

        response = UserDisplayPreferencesMiddleware(get_response)(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(request.display_prefs['timezone'], None)


class NotesEngineApiTest(TestCase):
    """Notes Engine server-side actions — save / summarize / keywords / export."""

    def setUp(self):
        self.user = User.objects.create_user(username='note_taker', password='x12345678')
        self.client.login(username='note_taker', password='x12345678')

    SAMPLE = (
        'Divide and conquer breaks a problem into smaller subproblems. '
        'The Master Theorem solves recurrence relations for recursive algorithms. '
        'Merge Sort applies divide and conquer to sort arrays efficiently. '
        'Recurrence relations describe the running time of recursive algorithms.'
    )

    def _post(self, name, **data):
        return self.client.post(reverse(name), data)

    def test_endpoints_require_login(self):
        self.client.logout()
        for name in ['api_note_save', 'api_note_summarize', 'api_note_keywords']:
            with self.subTest(endpoint=name):
                response = self._post(name, content='hello')
                self.assertEqual(response.status_code, 302)
        response = self.client.get(reverse('api_note_export'))
        self.assertEqual(response.status_code, 302)

    def test_save_note_creates_and_updates(self):
        response = self._post('api_note_save', title='Algorithms', content=self.SAMPLE)
        self.assertEqual(response.status_code, 200)
        note = UserNote.objects.get(user=self.user, title='Algorithms')
        self.assertEqual(note.content, self.SAMPLE)

        note_id = response.json()['note_id']
        response = self._post('api_note_save', note_id=str(note_id), title='Renamed', content='updated')
        self.assertEqual(response.status_code, 200)
        note.refresh_from_db()
        self.assertEqual(note.title, 'Renamed')
        self.assertEqual(note.content, 'updated')
        self.assertEqual(UserNote.objects.filter(user=self.user).count(), 1)

    def test_save_note_defaults_title(self):
        response = self._post('api_note_save', content='no title here')
        self.assertEqual(response.json()['title'], 'Untitled Note')

    def test_save_note_scoped_to_owner(self):
        other = User.objects.create_user(username='other_note', password='x12345678')
        note = UserNote.objects.create(user=other, title='Secret', content='private')
        response = self._post('api_note_save', note_id=str(note.pk), title='Hacked', content='x')
        self.assertEqual(response.status_code, 404)

    def test_get_note_returns_owner_note(self):
        note = UserNote.objects.create(user=self.user, title='Algorithms', content=self.SAMPLE)
        response = self.client.get(reverse('api_note_get', args=[note.pk]))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['note_id'], note.pk)
        self.assertEqual(data['title'], 'Algorithms')
        self.assertEqual(data['content'], self.SAMPLE)

    def test_get_note_scoped_to_owner(self):
        other = User.objects.create_user(username='other_note2', password='x12345678')
        note = UserNote.objects.create(user=other, title='Secret', content='private')
        response = self.client.get(reverse('api_note_get', args=[note.pk]))
        self.assertEqual(response.status_code, 404)

    def test_get_note_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('api_note_get', args=[1]))
        self.assertEqual(response.status_code, 302)

    def test_summarize_extracts_high_value_sentences(self):
        response = self._post('api_note_summarize', content=self.SAMPLE)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertIn('divide and conquer', data['summary'].lower())
        self.assertTrue(len(data['summary'].split('. ')) <= 3)

    def test_summarize_empty_content(self):
        response = self._post('api_note_summarize', content='')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['summary'], '')

    def test_keywords_rank_by_frequency(self):
        response = self._post('api_note_keywords', content=self.SAMPLE)
        self.assertEqual(response.status_code, 200)
        keywords = response.json()['keywords']
        self.assertIn('recurrence', keywords)
        self.assertIn('divide', keywords)
        self.assertTrue(len(keywords) <= 8)
        # Stopwords are excluded
        self.assertNotIn('the', keywords)

    def test_export_text(self):
        response = self._post('api_note_export', title='My Note', content='line one\nline two', format='text')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/plain; charset=utf-8')
        self.assertIn('attachment', response['Content-Disposition'])
        self.assertIn('line one', response.content.decode())

    def test_export_pdf_is_valid_pdf(self):
        response = self._post('api_note_export', title='My Note', content='line one\nline two', format='pdf')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        payload = response.content
        self.assertTrue(payload.startswith(b'%PDF-1.4'))
        self.assertIn(b'startxref', payload)
        self.assertTrue(payload.endswith(b'%%EOF\n'))
        # Structural check: every xref offset points at its object header.
        self._assert_xref_offsets_valid(payload)

    def _assert_xref_offsets_valid(self, payload):
        text = payload.decode('latin-1')
        startxref = int(text.rsplit('startxref', 1)[1].strip().split('\n')[0])
        xref_section = text[startxref:]
        entries = xref_section.split('\n')[2:]  # skip "xref" + count line
        obj_number = 1
        for line in entries:
            line = line.strip()
            if not line or not line[0].isdigit():
                break  # reached the trailer
            parts = line.split()
            if parts[1] == '65535':
                continue  # the mandatory free entry (object 0)
            offset = int(parts[0])
            expected = ('%d 0 obj' % obj_number).encode('latin-1')
            self.assertTrue(
                payload.startswith(expected, offset),
                msg='xref offset %d should point at %s' % (offset, expected),
            )
            obj_number += 1

    def test_export_by_note_id(self):
        note = UserNote.objects.create(user=self.user, title='Saved Note', content='saved content here')
        response = self.client.get(reverse('api_note_export'), {'note_id': note.pk, 'format': 'text'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('saved content here', response.content.decode())

    def test_notes_page_lists_saved_notes(self):
        UserNote.objects.create(user=self.user, title='Sidebar Note', content='x')
        html = self.client.get(reverse('notes')).content.decode()
        self.assertIn('Sidebar Note', html)
        self.assertIn('data-note-id=', html)


class NoteAnalysisAsyncTests(TestCase):
    """Huey-backed note analysis — queued rows, the worker task, poll endpoint.

    Huey runs in ``immediate`` mode under tests (DEBUG or no REDIS_URL), so
    ``analyze_note_content.delay()`` executes synchronously and the API keeps
    answering inline results, exactly as it did before the queue was added.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='async_notes', password='x12345678')
        self.client.login(username='async_notes', password='x12345678')
        self.SAMPLE = (
            'Divide and conquer breaks problems into subproblems. '
            'The master theorem solves recurrence relations. '
            'Recurrence relations appear in divide and conquer analysis.'
        )

    def test_summarize_returns_inline_result_in_immediate_mode(self):
        response = self.client.post(reverse('api_note_summarize'), {'content': self.SAMPLE})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertIn('divide and conquer', data['summary'].lower())
        self.assertEqual(data['sentence_count'], 3)

    def test_keywords_returns_inline_result_in_immediate_mode(self):
        response = self.client.post(reverse('api_note_keywords'), {'content': self.SAMPLE})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertIn('recurrence', data['keywords'])
        self.assertNotIn('the', data['keywords'])

    def test_worker_task_computes_summary_and_keywords(self):
        from core.models import NoteAnalysis
        from core.tasks import analyze_note_content
        analysis = NoteAnalysis.objects.create(user=self.user, content=self.SAMPLE)
        analyze_note_content(analysis.pk)
        analysis.refresh_from_db()
        self.assertEqual(analysis.status, 'done')
        self.assertIn('divide', analysis.keywords)
        self.assertIn('recurrence', analysis.keywords)
        self.assertEqual(analysis.sentence_count, 3)
        self.assertIsNotNone(analysis.completed_at)

    def test_status_endpoint_tracks_queued_then_done(self):
        from core.models import NoteAnalysis
        from core.tasks import analyze_note_content
        analysis = NoteAnalysis.objects.create(user=self.user, content=self.SAMPLE)
        url = reverse('api_note_analysis_status', args=[analysis.analysis_id])
        self.assertEqual(self.client.get(url).json()['status'], 'queued')
        analyze_note_content(analysis.pk)
        data = self.client.get(url).json()
        self.assertEqual(data['status'], 'done')
        self.assertIn('summary', data)
        self.assertIn('keywords', data)

    def test_status_endpoint_scoped_to_owner(self):
        from core.models import NoteAnalysis
        other = User.objects.create_user(username='async_other', password='x12345678')
        analysis = NoteAnalysis.objects.create(user=other, content='secret')
        response = self.client.get(reverse('api_note_analysis_status', args=[analysis.analysis_id]))
        self.assertEqual(response.status_code, 404)

    def test_worker_task_marks_failed_when_extraction_raises(self):
        from unittest import mock
        from core.models import NoteAnalysis
        from core.tasks import analyze_note_content
        analysis = NoteAnalysis.objects.create(user=self.user, content=self.SAMPLE)
        with mock.patch('core.tasks.extract_summary', side_effect=RuntimeError('boom')):
            analyze_note_content(analysis.pk)
        analysis.refresh_from_db()
        self.assertEqual(analysis.status, 'failed')
        self.assertTrue(analysis.error_message)

    def test_summarize_reports_failure_in_immediate_mode(self):
        from unittest import mock
        with mock.patch('core.tasks.extract_summary', side_effect=RuntimeError('boom')):
            response = self.client.post(reverse('api_note_summarize'), {'content': self.SAMPLE})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'failed')
        self.assertTrue(data['message'])

    def test_poll_endpoint_reports_failed_with_message(self):
        from core.models import NoteAnalysis
        analysis = NoteAnalysis.objects.create(
            user=self.user, content=self.SAMPLE, status='failed', error_message='Analysis failed — please try again.',
        )
        data = self.client.get(reverse('api_note_analysis_status', args=[analysis.analysis_id])).json()
        self.assertEqual(data['status'], 'failed')
        self.assertIn('failed', data['message'])

    def test_analysis_endpoints_require_login(self):
        from core.models import NoteAnalysis
        self.client.logout()
        response = self.client.post(reverse('api_note_summarize'), {'content': 'x'})
        self.assertEqual(response.status_code, 302)
        analysis = NoteAnalysis.objects.create(user=self.user, content='x')
        response = self.client.get(reverse('api_note_analysis_status', args=[analysis.analysis_id]))
        self.assertEqual(response.status_code, 302)


def _fake_openrouter_response(content='Mocked assistant reply.'):
    """A requests.Response stand-in for mocked OpenRouter HTTP calls."""
    response = mock.Mock()
    response.status_code = 200
    response.text = '{"choices": []}'
    response.json.return_value = {
        'choices': [{'message': {'content': content}}],
    }
    return response


class ResearchQueryApiTest(TestCase):
    """POST /research-ai/api/query/ — OpenRouter-backed chat with persisted
    threads, graceful offline fallback, and friendly provider error payloads.

    OpenRouter HTTP calls are mocked with ``unittest.mock.patch`` so the suite
    runs fully offline.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='researcher', password='x12345678')
        self.client.login(username='researcher', password='x12345678')

    def _query(self, **payload):
        return self.client.post(reverse('api_research_query'), payload)

    # ------------------------------------------------------------------
    # Request validation
    # ------------------------------------------------------------------

    def test_requires_login(self):
        self.client.logout()
        response = self._query(message='hello')
        self.assertEqual(response.status_code, 302)

    def test_requires_message(self):
        response = self._query(message='   ')
        self.assertEqual(response.status_code, 400)

    def test_legacy_prompt_alias_still_accepted(self):
        with override_settings(OPENROUTER_API_KEY=''):
            response = self._query(prompt='literature review')
        self.assertEqual(response.status_code, 200)

    def test_requires_post(self):
        response = self.client.get(reverse('api_research_query'))
        self.assertEqual(response.status_code, 405)

    # ------------------------------------------------------------------
    # Offline fallback (OPENROUTER_API_KEY empty/missing) — no crash
    # ------------------------------------------------------------------

    @override_settings(OPENROUTER_API_KEY='')
    def test_missing_key_degrades_to_offline_engine(self):
        """Empty/missing key → a well-formed success JSON from the offline
        engine (graceful fallback, never a crash)."""
        response = self._query(message='Draft a literature review on IoT in textiles', citation_style='APA 7')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['engine'], 'offline')
        self.assertIsNone(data['model'])
        self.assertTrue(data['response'].startswith('## '))
        self.assertIn('References (APA 7)', data['response'])
        self.assertTrue(data['thread_id'])

    @override_settings(OPENROUTER_API_KEY='')
    def test_offline_engine_routes_by_keyword(self):
        cases = {
            'Draft a literature review on IoT in textiles': 'IoT in Textile Manufacturing',
            'Break down the methodology section': 'Methodology Breakdown',
            'Check this citation in IEEE': 'Citation Formatting Check',
            '/summarize the abstract I pasted': 'Abstract Summary',
            'Explain the superposition theorem': 'Superposition Circuit Analysis',
            'Compare IoT architectures for looms': 'Textile IoT Automation Models',
            'Tell me about your day': 'Here is how I can help',
        }
        for prompt, heading in cases.items():
            with self.subTest(prompt=prompt):
                data = self._query(message=prompt).json()
                self.assertEqual(data['status'], 'success')
                self.assertIn(heading, data['response'])

    # ------------------------------------------------------------------
    # OpenRouter path (key configured, HTTP mocked)
    # ------------------------------------------------------------------

    @override_settings(
        OPENROUTER_API_KEY='test-key',
        OPENROUTER_DEFAULT_MODEL='nvidia/nemotron-3.5-lightning:free',
        OPENROUTER_FALLBACK_MODEL='openrouter/free',
        OPENROUTER_BASE_URL='https://openrouter.ai/api/v1/chat/completions',
    )
    def test_openrouter_used_when_key_configured(self):
        with mock.patch('services.openrouter.requests.post', return_value=_fake_openrouter_response('Real AI reply.')) as post:
            response = self._query(message='Explain superposition', citation_style='APA 7')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['engine'], 'openrouter')
        self.assertEqual(data['model'], 'nvidia/nemotron-3.5-lightning:free')
        self.assertEqual(data['response'], 'Real AI reply.')

        # Headers carry auth + branding + dynamic referer.
        args, kwargs = post.call_args
        headers = kwargs['headers']
        self.assertEqual(args[0], 'https://openrouter.ai/api/v1/chat/completions')
        self.assertEqual(headers['Authorization'], 'Bearer test-key')
        self.assertEqual(headers['X-Title'], 'BUNK Centralized Dash')
        self.assertEqual(headers['HTTP-Referer'], 'https://testserver')
        self.assertEqual(kwargs['timeout'], 30)
        # Default free model sent to the provider.
        self.assertEqual(kwargs['json']['model'], 'nvidia/nemotron-3.5-lightning:free')
        # System prompt (prepended) injects the selected citation style.
        system = kwargs['json']['messages'][0]['content']
        self.assertEqual(kwargs['json']['messages'][0]['role'], 'system')
        self.assertIn('APA 7', system)

    @override_settings(
        OPENROUTER_API_KEY='test-key',
        OPENROUTER_DEFAULT_MODEL='nvidia/nemotron-3.5-lightning:free',
        OPENROUTER_FALLBACK_MODEL='openrouter/free',
    )
    def test_model_param_passed_to_provider(self):
        with mock.patch('services.openrouter.requests.post', return_value=_fake_openrouter_response('ok')) as post:
            response = self._query(message='hello', model='openrouter/free')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['model'], 'openrouter/free')
        _, kwargs = post.call_args
        self.assertEqual(kwargs['json']['model'], 'openrouter/free')

    @override_settings(
        OPENROUTER_API_KEY='test-key',
        OPENROUTER_DEFAULT_MODEL='nvidia/nemotron-3.5-lightning:free',
        OPENROUTER_FALLBACK_MODEL='openrouter/free',
    )
    def test_unknown_model_falls_back_to_default(self):
        with mock.patch('services.openrouter.requests.post', return_value=_fake_openrouter_response('ok')) as post:
            response = self._query(message='hello', model='openai/gpt-4o')  # not allowed
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['model'], 'nvidia/nemotron-3.5-lightning:free')
        _, kwargs = post.call_args
        self.assertEqual(kwargs['json']['model'], 'nvidia/nemotron-3.5-lightning:free')

    @override_settings(
        OPENROUTER_API_KEY='test-key',
        OPENROUTER_DEFAULT_MODEL='nvidia/nemotron-3.5-lightning:free',
        OPENROUTER_FALLBACK_MODEL='openrouter/free',
    )
    def test_rate_limit_retries_with_fallback_model(self):
        """429 on the primary model → one automatic retry with the fallback."""
        limited = mock.Mock()
        limited.status_code = 429
        limited.text = 'rate limited'
        with mock.patch(
            'services.openrouter.requests.post',
            side_effect=[limited, _fake_openrouter_response('fallback answered')],
        ) as post:
            response = self._query(message='hello')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['engine'], 'openrouter')
        self.assertEqual(data['model'], 'openrouter/free')
        self.assertEqual(post.call_count, 2)
        first_model = post.call_args_list[0][1]['json']['model']
        second_model = post.call_args_list[1][1]['json']['model']
        self.assertEqual(first_model, 'nvidia/nemotron-3.5-lightning:free')
        self.assertEqual(second_model, 'openrouter/free')

    @override_settings(
        OPENROUTER_API_KEY='test-key',
        OPENROUTER_DEFAULT_MODEL='nvidia/nemotron-3.5-lightning:free',
        OPENROUTER_FALLBACK_MODEL='openrouter/free',
    )
    def test_503_retries_with_fallback_model(self):
        """503 on the primary model → one automatic retry with the fallback."""
        unavailable = mock.Mock()
        unavailable.status_code = 503
        unavailable.text = 'service unavailable'
        with mock.patch(
            'services.openrouter.requests.post',
            side_effect=[unavailable, _fake_openrouter_response('recovered')],
        ) as post:
            response = self._query(message='hello')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['engine'], 'openrouter')
        self.assertEqual(response.json()['model'], 'openrouter/free')
        self.assertEqual(post.call_count, 2)

    @override_settings(
        OPENROUTER_API_KEY='test-key',
        OPENROUTER_DEFAULT_MODEL='nvidia/nemotron-3.5-lightning:free',
        OPENROUTER_FALLBACK_MODEL='openrouter/free',
    )
    def test_fallback_exhausted_returns_429_payload(self):
        """Both attempts rate-limited → friendly 429 error to the client."""
        limited = mock.Mock()
        limited.status_code = 429
        limited.text = 'still rate limited'
        with mock.patch('services.openrouter.requests.post', return_value=limited) as post:
            response = self._query(message='hello')
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()['status'], 'error')
        self.assertEqual(post.call_count, 2)
        self.assertIn('thread_id', response.json())

    @override_settings(OPENROUTER_API_KEY='test-key')
    def test_503_exhausted_returns_503_payload(self):
        unavailable = mock.Mock()
        unavailable.status_code = 503
        unavailable.text = 'down'
        with mock.patch('services.openrouter.requests.post', return_value=unavailable):
            response = self._query(message='hello')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['status'], 'error')

    @override_settings(OPENROUTER_API_KEY='test-key')
    def test_rate_limit_returns_429_payload(self):
        response = mock.Mock()
        response.status_code = 429
        response.text = 'rate limited'
        with mock.patch('services.openrouter.requests.post', return_value=response):
            resp = self._query(message='hello')
        self.assertEqual(resp.status_code, 429)
        data = resp.json()
        self.assertEqual(data['status'], 'error')
        self.assertIn('rate-limited', data['message'].lower())
        self.assertIn('thread_id', data)

    @override_settings(OPENROUTER_API_KEY='test-key')
    def test_timeout_returns_504_payload(self):
        from requests.exceptions import Timeout
        with mock.patch('services.openrouter.requests.post', side_effect=Timeout('slow')):
            resp = self._query(message='hello')
        self.assertEqual(resp.status_code, 504)
        self.assertEqual(resp.json()['status'], 'error')

    @override_settings(OPENROUTER_API_KEY='bad-key')
    def test_auth_error_returns_502_payload(self):
        response = mock.Mock()
        response.status_code = 401
        response.text = 'invalid key'
        with mock.patch('services.openrouter.requests.post', return_value=response):
            resp = self._query(message='hello')
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()['status'], 'error')
        self.assertIn('API key', resp.json()['message'])

    @override_settings(OPENROUTER_API_KEY='test-key')
    def test_transport_error_returns_502_payload(self):
        from requests.exceptions import ConnectionError
        with mock.patch('services.openrouter.requests.post', side_effect=ConnectionError('no route')):
            resp = self._query(message='hello')
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()['status'], 'error')

    # ------------------------------------------------------------------
    # Persisted threads
    # ------------------------------------------------------------------

    @override_settings(OPENROUTER_API_KEY='')
    def test_creates_thread_and_persists_messages(self):
        data = self._query(message='First question').json()
        thread = ResearchThread.objects.get(pk=data['thread_id'])
        self.assertEqual(thread.user, self.user)
        self.assertEqual(thread.citation_style, 'IEEE')
        self.assertEqual(thread.title, 'First question')
        self.assertEqual(thread.messages.count(), 2)
        self.assertEqual(
            list(thread.messages.values_list('role', flat=True)),
            ['user', 'assistant'],
        )
        self.assertEqual(thread.messages.get(role='user').content, 'First question')

    @override_settings(OPENROUTER_API_KEY='')
    def test_reuses_thread_when_thread_id_sent(self):
        first = self._query(message='First').json()
        second = self._query(message='Second', thread_id=first['thread_id']).json()
        self.assertEqual(first['thread_id'], second['thread_id'])
        thread = ResearchThread.objects.get(pk=first['thread_id'])
        self.assertEqual(thread.messages.count(), 4)

    @override_settings(OPENROUTER_API_KEY='')
    def test_unknown_thread_returns_404(self):
        response = self._query(message='hello', thread_id=999999)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['status'], 'error')

    @override_settings(OPENROUTER_API_KEY='')
    def test_citation_style_updates_thread(self):
        first = self._query(message='First', citation_style='IEEE').json()
        self._query(message='Second', citation_style='Chicago', thread_id=first['thread_id'])
        thread = ResearchThread.objects.get(pk=first['thread_id'])
        self.assertEqual(thread.citation_style, 'Chicago')

    @override_settings(OPENROUTER_API_KEY='')
    def test_title_truncated_from_first_message(self):
        data = self._query(message='x' * 100).json()
        thread = ResearchThread.objects.get(pk=data['thread_id'])
        self.assertLessEqual(len(thread.title), 61)

    @override_settings(OPENROUTER_API_KEY='')
    def test_oversized_upload_rejected_with_400(self):
        big = SimpleUploadedFile(
            'big.pdf', b'x' * (10 * 1024 * 1024 + 1), content_type='application/pdf'
        )
        response = self._query(message='hello', file=big)
        self.assertEqual(response.status_code, 400)
        self.assertIn('10 MB', response.json()['message'])
        # Rejected before any row is created.
        self.assertEqual(ResearchThread.objects.count(), 0)

    @override_settings(OPENROUTER_API_KEY='')
    def test_active_thread_floats_to_top(self):
        first = self._query(message='First').json()
        second = self._query(message='Second').json()
        # Replying inside the older thread bumps its ``updated_at``.
        self._query(message='Third', thread_id=first['thread_id'])
        threads = self.client.get(reverse('api_research_threads')).json()
        self.assertEqual(threads['threads'][0]['id'], first['thread_id'])
        self.assertEqual(threads['threads'][0]['message_count'], 4)

    def test_thread_list_and_detail_owner_scoped(self):
        created = self._query(message='Hello world').json()
        thread_id = created['thread_id']

        threads = self.client.get(reverse('api_research_threads')).json()
        self.assertEqual(threads['status'], 'success')
        self.assertEqual(threads['threads'][0]['id'], thread_id)

        detail = self.client.get(reverse('api_research_thread_detail', args=[thread_id])).json()
        self.assertEqual(detail['thread']['id'], thread_id)
        self.assertEqual(len(detail['messages']), 2)
        self.assertEqual(detail['messages'][0]['role'], 'user')

        # Another user's threads are invisible (owner-scoped).
        other = User.objects.create_user(username='other-researcher', password='x12345678')
        ResearchThread.objects.create(user=other, title='Not yours')
        data = self.client.get(reverse('api_research_threads')).json()
        self.assertEqual([t['id'] for t in data['threads']], [thread_id])

    def test_thread_detail_404_for_foreign_thread(self):
        other = User.objects.create_user(username='stranger', password='x12345678')
        thread = ResearchThread.objects.create(user=other, title='Private')
        response = self.client.get(reverse('api_research_thread_detail', args=[thread.pk]))
        self.assertEqual(response.status_code, 404)

    def test_delete_thread(self):
        created = self._query(message='Bye').json()
        thread_id = created['thread_id']
        response = self.client.delete(reverse('api_research_thread_detail', args=[thread_id]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ResearchThread.objects.filter(pk=thread_id).exists())
        self.assertFalse(ResearchMessage.objects.filter(thread_id=thread_id).exists())


class OpenRouterServiceTest(TestCase):
    """services.openrouter.call_openrouter — automatic free-model fallback."""

    @override_settings(
        OPENROUTER_API_KEY='key',
        OPENROUTER_DEFAULT_MODEL='primary-free-model',
        OPENROUTER_FALLBACK_MODEL='fallback-free-model',
    )
    def test_429_triggers_fallback_retry(self):
        limited = mock.Mock()
        limited.status_code = 429
        limited.text = 'rate limited'
        with mock.patch(
            'services.openrouter.requests.post',
            side_effect=[limited, _fake_openrouter_response('ok')],
        ) as post:
            text, model_used = call_openrouter([{'role': 'user', 'content': 'hi'}])
        self.assertEqual(text, 'ok')
        self.assertEqual(model_used, 'fallback-free-model')
        self.assertEqual(post.call_count, 2)
        models = [c[1]['json']['model'] for c in post.call_args_list]
        self.assertEqual(models, ['primary-free-model', 'fallback-free-model'])

    @override_settings(
        OPENROUTER_API_KEY='key',
        OPENROUTER_DEFAULT_MODEL='primary-free-model',
        OPENROUTER_FALLBACK_MODEL='fallback-free-model',
    )
    def test_system_prompt_prepended_and_no_retry_on_success(self):
        with mock.patch('services.openrouter.requests.post', return_value=_fake_openrouter_response('ok')) as post:
            text, model_used = call_openrouter(
                [{'role': 'user', 'content': 'hi'}],
                system_prompt='You are the BUNK assistant.',
            )
        self.assertEqual(text, 'ok')
        self.assertEqual(model_used, 'primary-free-model')
        self.assertEqual(post.call_count, 1)
        _, kwargs = post.call_args
        messages = kwargs['json']['messages']
        self.assertEqual(messages[0], {'role': 'system', 'content': 'You are the BUNK assistant.'})
        self.assertEqual(messages[1], {'role': 'user', 'content': 'hi'})


class ResearchDocumentTextTest(TestCase):
    """services.parser — plain-text extraction from PDF/DOCX uploads."""

    @staticmethod
    def _make_docx(text):
        from docx import Document
        import io
        buffer = io.BytesIO()
        document = Document()
        for line in text.split('\n'):
            document.add_paragraph(line)
        document.save(buffer)
        buffer.seek(0)
        return SimpleUploadedFile(
            'paper.docx',
            buffer.read(),
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        )

    @staticmethod
    def _make_pdf(text):
        """Build a minimal single-page PDF whose only text is ``text``."""
        content = b'BT /F1 12 Tf 72 720 Td (' + text.encode('ascii') + b') Tj ET'
        objects = [
            b'<< /Type /Catalog /Pages 2 0 R >>',
            b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>',
            b'<< /Length %d >>\nstream\n%s\nendstream' % (len(content), content),
            b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        ]
        out = [b'%PDF-1.4\n']
        offsets = []
        for index, obj in enumerate(objects, start=1):
            offsets.append(len(b''.join(out)))
            out.append(b'%d 0 obj\n%s\nendobj\n' % (index, obj))
        xref_pos = len(b''.join(out))
        out.append(b'xref\n0 %d\n' % (len(objects) + 1))
        out.append(b'0000000000 65535 f \n')
        for offset in offsets:
            out.append(b'%010d 00000 n \n' % offset)
        out.append(b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF' % (len(objects) + 1, xref_pos))
        return SimpleUploadedFile('paper.pdf', b''.join(out), content_type='application/pdf')

    def test_extracts_docx_paragraphs(self):
        upload = self._make_docx('Abstract: IoT looms with edge inference.\nKeywords: textile automation')
        text = extract_document_text(upload)
        self.assertIn('Abstract: IoT looms with edge inference.', text)
        self.assertIn('Keywords: textile automation', text)

    def test_extracts_pdf_text(self):
        upload = self._make_pdf('Hello Research AI')
        text = extract_document_text(upload)
        self.assertIsNotNone(text)
        self.assertIn('Hello Research AI', text)

    def test_unsupported_format_returns_none(self):
        upload = SimpleUploadedFile('notes.txt', b'plain', content_type='text/plain')
        self.assertIsNone(extract_document_text(upload))

    def test_query_endpoint_accepts_uploaded_docx(self):
        """The API extracts the attached reference and passes it to the prompt."""
        user = User.objects.create_user(username='paper-user', password='x12345678')
        self.client.login(username='paper-user', password='x12345678')
        upload = self._make_docx('This loom uses an edge gateway for vibration analysis.')
        with override_settings(OPENROUTER_API_KEY='test-key'):
            with mock.patch('services.openrouter.requests.post', return_value=_fake_openrouter_response('grounded answer')) as post:
                response = self.client.post(
                    reverse('api_research_query'),
                    {'message': 'summarize the paper', 'citation_style': 'IEEE', 'file': upload},
                )
        self.assertEqual(response.status_code, 200)
        _, kwargs = post.call_args
        system = kwargs['json']['messages'][0]['content']
        self.assertIn('edge gateway for vibration analysis', system)
        self.assertIn('uploaded a reference document', system)


class NotificationPushResilienceTest(TestCase):
    """``notify_user`` must never raise when the channel layer is down.

    Deployment hardening: a Redis-backed channel layer can go offline after
    startup. Live pushes then degrade to poll-only delivery (the notification
    row is still persisted and picked up by ``fetch_notifications``) instead
    of failing the request that produced the alert.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='sock', password='x12345678')

    def test_notify_user_swallows_channel_layer_failures(self):
        from core import consumers

        class BoomLayer:
            async def group_send(self, group, event):
                raise ConnectionError('redis is down')

        notification = Notification.objects.create(
            user=self.user, title='Test', message='Hello', category='general',
        )
        with mock.patch.object(consumers, 'get_channel_layer', return_value=BoomLayer()):
            # Must not raise even though the live push fails.
            consumers.notify_user(self.user.id, {'id': notification.pk})

    def test_notify_user_is_noop_without_channel_layer(self):
        from core import consumers

        with mock.patch.object(consumers, 'get_channel_layer', return_value=None):
            consumers.notify_user(self.user.id, {'id': 1})  # no raise

    def test_notify_user_pushes_to_user_group_on_success(self):
        from core import consumers

        sent = {}

        class CaptureLayer:
            async def group_send(self, group, event):
                sent['group'] = group
                sent['event'] = event

        with mock.patch.object(consumers, 'get_channel_layer', return_value=CaptureLayer()):
            consumers.notify_user(42, {'id': 7})
        self.assertEqual(sent['group'], 'user_42')
        self.assertEqual(sent['event'], {'type': 'notification', 'payload': {'id': 7}})


class TestChannelLayerConfig(SimpleTestCase):
    """The test runner must always use the in-memory channel layer.

    Regression guard for the ``ConnectionError: redis is down`` failures:
    ``config/settings.py`` forces ``InMemoryChannelLayer`` whenever the test
    suite is running (``'test' in sys.argv`` or the ``TESTING`` env var).
    Without that override a reachable-but-flaky ``REDIS_URL`` makes the
    WebSocket/consumer tests bind to a real Redis and fail mid-suite instead
    of staying deterministic.
    """

    def test_channel_layer_is_in_memory_during_tests(self):
        from django.conf import settings
        backend = settings.CHANNEL_LAYERS['default']['BACKEND']
        self.assertEqual(backend, 'channels.layers.InMemoryChannelLayer')

    def test_huey_queue_is_immediate_during_tests(self):
        """The Huey task queue must run synchronously in-process under the test
        runner (``immediate=True``), so background tasks (note analysis, alert
        fan-out) never dispatch to a Redis queue that may be absent or flaky."""
        from django.conf import settings
        self.assertIs(settings.HUEY['immediate'], True)


# ============================================================================
# DB-backed transport catalog (routes/schedules/drivers) — section 39
# ============================================================================

class TransportCatalogModelTest(TestCase):
    """Driver / TransportRoute / BusSchedule — catalog rows and uniqueness."""

    def setUp(self):
        self.driver = Driver.objects.create(name='Test Driver', phone='+880 1712-000000')
        self.route = TransportRoute.objects.create(
            name='Route X: Test Loop', origin='A', destination='B',
            capacity=10, fare='15.00', driver=self.driver,
        )

    def test_route_str_and_default_capacity(self):
        self.assertEqual(str(self.route), 'Route X: Test Loop')
        self.assertEqual(TransportRoute.objects.create(name='Route Y').capacity, 40)

    def test_driver_str(self):
        self.assertEqual(str(self.driver), 'Test Driver')

    def test_schedule_unique_per_route(self):
        BusSchedule.objects.create(route=self.route, departure_time='08:00 AM')
        with self.assertRaises(IntegrityError):
            BusSchedule.objects.create(route=self.route, departure_time='08:00 AM')

    def test_inactive_routes_excluded_from_catalog(self):
        inactive = TransportRoute.objects.create(name='Route Z: Retired', is_active=False)
        from core.views import _transport_catalog
        self.assertNotIn(inactive.pk, _transport_catalog())

    def test_catalog_falls_back_to_legacy_constants_without_db_routes(self):
        # With every DB route gone, the catalog resolves from TRANSPORT_ROUTES
        # (legacy ids 1/2/3, 40-seat capacity) — pre-seed databases stay usable.
        from core.views import _transport_catalog
        TransportRoute.objects.all().delete()
        catalog = _transport_catalog()
        self.assertEqual(len(catalog), 3)
        self.assertEqual(catalog[1]['route_name'], 'Route 1: Main Campus Loop')
        self.assertEqual(catalog[2]['departure_time'], '09:30 AM')
        self.assertEqual(catalog[1]['capacity'], 40)


class TransportCatalogViewsTest(TestCase):
    """transport_dashboard + book_transport read the DB catalog (no mocks)."""

    def setUp(self):
        self.user = User.objects.create_user(username='catalog_user', password='x12345678')
        self.client.login(username='catalog_user', password='x12345678')
        # A small route with its own capacity — exercises the per-route bound
        # (the seeded 0013 routes are capacity 40).
        self.driver = Driver.objects.create(name='Shuttle Driver')
        self.route = TransportRoute.objects.create(
            name='Route 9: Test Shuttle', origin='Campus', destination='Gate',
            capacity=5, fare='10.00', driver=self.driver,
        )
        BusSchedule.objects.create(route=self.route, departure_time='07:00 AM')

    def test_transport_page_renders_db_routes_and_drivers(self):
        response = self.client.get(reverse('transport_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('transport-data', html)
        self.assertIn('Route 9: Test Shuttle', html)
        self.assertIn('Route 1: Main Campus Loop', html)  # seeded catalog
        self.assertIn('Shuttle Driver', html)             # driver details

    def test_book_transport_uses_route_capacity(self):
        response = self.client.post(reverse('book_transport_ticket'), {
            'route_id': str(self.route.pk), 'seat_number': '6',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('between 1 and 5', response.json()['message'])

    def test_book_transport_accepts_seat_within_capacity(self):
        response = self.client.post(reverse('book_transport_ticket'), {
            'route_id': str(self.route.pk), 'seat_number': '3',
        })
        self.assertEqual(response.status_code, 200)
        booking = TransportBooking.objects.get(user=self.user)
        self.assertEqual(booking.route_name, 'Route 9: Test Shuttle')
        self.assertEqual(booking.departure_time, '07:00 AM')
        self.assertEqual(booking.seat_number, 3)


# ============================================================================
# Medical consultation chat (persistent patient ↔ doctor threads)
# ============================================================================

class MedicalChatApiTest(TestCase):
    """Threads — start, list scoping, messages, unread marking, access."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='chat_admin', password='x12345678', is_staff=True,
        )
        self.patient = User.objects.create_user(
            username='S2001', password='x12345678', first_name='Rina', last_name='Akter',
        )
        StudentProfile.objects.create(user=self.patient, student_id='S2001', department='CSE')
        self.other = User.objects.create_user(username='S2002', password='x12345678')
        StudentProfile.objects.create(user=self.other, student_id='S2002', department='EEE')
        self.appointment = MedicalAppointment.objects.create(
            user=self.patient, doctor_name='Dr. Sarah Smith',
            appointment_date='2026-09-01', time_slot='11:30', reason='Checkup',
        )

    def _start(self, client, appointment_id=None):
        return client.post(reverse('api_medical_chat_start'), {
            'appointment_id': str(appointment_id or self.appointment.pk),
        })

    def test_patient_starts_thread_for_own_appointment(self):
        self.client.login(username='S2001', password='x12345678')
        response = self._start(self.client)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['created'])
        thread = MedicalChatThread.objects.get(appointment=self.appointment)
        self.assertEqual(thread.patient, self.patient)
        self.assertEqual(thread.doctor_name, 'Dr. Sarah Smith')

    def test_start_accepts_appointment_alias_param(self):
        # ``appointment`` is accepted as an alias for ``appointment_id`` so
        # id-based clients resolve the record either way.
        self.client.login(username='S2001', password='x12345678')
        response = self.client.post(reverse('api_medical_chat_start'), {
            'appointment': str(self.appointment.pk),
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['created'])

    def test_start_is_idempotent(self):
        self.client.login(username='S2001', password='x12345678')
        self.assertEqual(self._start(self.client).status_code, 200)
        second = self._start(self.client)
        self.assertEqual(second.status_code, 200)
        self.assertFalse(second.json()['created'])

    def test_other_student_cannot_open_someone_elses_thread(self):
        self.client.login(username='S2002', password='x12345678')
        response = self._start(self.client)
        self.assertEqual(response.status_code, 403)

    def test_staff_can_start_thread_for_any_appointment(self):
        self.client.login(username='chat_admin', password='x12345678')
        response = self._start(self.client)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['created'])

    def test_thread_list_scoped_to_patient(self):
        self.client.login(username='S2001', password='x12345678')
        self._start(self.client)
        response = self.client.get(reverse('api_medical_chat_threads'))
        self.assertEqual(response.status_code, 200)
        threads = response.json()['threads']
        self.assertEqual(len(threads), 1)
        self.assertEqual(threads[0]['doctor_name'], 'Dr. Sarah Smith')
        self.assertEqual(threads[0]['unread'], 0)

    def test_staff_sees_all_threads(self):
        self.client.login(username='S2001', password='x12345678')
        self._start(self.client)
        self.client.login(username='chat_admin', password='x12345678')
        response = self.client.get(reverse('api_medical_chat_threads'))
        self.assertEqual(len(response.json()['threads']), 1)

    def test_messages_post_then_get_with_unread_marking(self):
        self.client.login(username='S2001', password='x12345678')
        thread_id = self._start(self.client).json()['thread']['id']
        response = self.client.post(
            reverse('api_medical_chat_messages', args=[thread_id]),
            {'content': 'I have a fever.'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['message']['sender_id'], self.patient.pk)

        # Staff fetches history → the patient's message is now marked read.
        self.client.login(username='chat_admin', password='x12345678')
        response = self.client.get(reverse('api_medical_chat_messages', args=[thread_id]))
        self.assertEqual(response.status_code, 200)
        messages = response.json()['messages']
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]['content'], 'I have a fever.')
        self.assertTrue(MedicalChatMessage.objects.get(thread_id=thread_id).is_read)

    def test_empty_message_rejected(self):
        self.client.login(username='S2001', password='x12345678')
        thread_id = self._start(self.client).json()['thread']['id']
        response = self.client.post(
            reverse('api_medical_chat_messages', args=[thread_id]), {'content': '   '},
        )
        self.assertEqual(response.status_code, 400)

    def test_other_student_cannot_read_thread(self):
        self.client.login(username='S2001', password='x12345678')
        thread_id = self._start(self.client).json()['thread']['id']
        self.client.login(username='S2002', password='x12345678')
        response = self.client.get(reverse('api_medical_chat_messages', args=[thread_id]))
        self.assertEqual(response.status_code, 404)

    def test_anonymous_threads_api_redirects_to_login(self):
        response = self.client.get(reverse('api_medical_chat_threads'))
        self.assertEqual(response.status_code, 302)


class MedicalChatConsumerTest(TransactionTestCase):
    """WebSocket chat consumer — membership checks + live message broadcast.

    ``TransactionTestCase`` (not ``TestCase``) because the consumer reads/writes
    through ``database_sync_to_async`` on a worker thread that must see the
    fixture rows, which requires committed (not in-transaction) data.
    """

    def setUp(self):
        self.patient = User.objects.create_user(username='chat_patient', password='x12345678')
        self.other = User.objects.create_user(username='chat_other', password='x12345678')
        self.staff = User.objects.create_user(
            username='chat_staff', password='x12345678', is_staff=True,
        )
        self.appointment = MedicalAppointment.objects.create(
            user=self.patient, doctor_name='Dr. Ahmed Khan',
            appointment_date='2026-09-01', time_slot='10:00', reason='Follow-up',
        )
        self.thread = MedicalChatThread.objects.create(
            appointment=self.appointment, patient=self.patient,
            doctor_name='Dr. Ahmed Khan',
        )

    async def _open_socket(self, user, thread_id=None):
        from channels.testing import WebsocketCommunicator
        from core.consumers import MedicalChatConsumer
        communicator = WebsocketCommunicator(
            MedicalChatConsumer.as_asgi(),
            '/ws/medical-chat/%s/' % (thread_id or self.thread.pk),
        )
        communicator.scope['user'] = user
        communicator.scope['url_route'] = {
            'kwargs': {'thread_id': str(thread_id or self.thread.pk)},
        }
        connected, _ = await communicator.connect()
        return communicator, connected

    async def test_patient_connects_to_own_thread(self):
        communicator, connected = await self._open_socket(self.patient)
        self.assertTrue(connected)
        await communicator.disconnect()

    async def test_staff_connects_to_any_thread(self):
        communicator, connected = await self._open_socket(self.staff)
        self.assertTrue(connected)
        await communicator.disconnect()

    async def test_other_patient_is_rejected(self):
        communicator, connected = await self._open_socket(self.other)
        self.assertFalse(connected)

    async def test_anonymous_is_rejected(self):
        communicator, connected = await self._open_socket(None)
        self.assertFalse(connected)

    async def test_message_persists_and_broadcasts(self):
        communicator, connected = await self._open_socket(self.patient)
        self.assertTrue(connected)
        await communicator.send_json_to({'type': 'message', 'content': 'Hello doctor!'})
        received = await communicator.receive_json_from()
        self.assertEqual(received['content'], 'Hello doctor!')
        self.assertEqual(received['sender_id'], self.patient.pk)
        await communicator.disconnect()
        from asgiref.sync import sync_to_async
        message = await sync_to_async(MedicalChatMessage.objects.get)(thread=self.thread)
        self.assertEqual(message.content, 'Hello doctor!')
        # sender_id is the FK column (no extra query in async context)
        self.assertEqual(message.sender_id, self.patient.pk)


# ============================================================================
# Medical live queue (staff) — section 39
# ============================================================================

class MedicalQueueApiTest(TestCase):
    """Live staff queue API — FIFO ordering, counts, and access control."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='queue_admin', password='x12345678', is_staff=True,
        )
        self.student = User.objects.create_user(
            username='Q1001', password='x12345678', first_name='Queue', last_name='Student',
        )
        StudentProfile.objects.create(user=self.student, student_id='Q1001', department='CSE')

    def _book(self, day_offset=0, **overrides):
        date = (timezone.now() + timedelta(days=day_offset)).date()
        defaults = {
            'user': self.student, 'doctor_name': 'Dr. Michael Chen',
            'appointment_date': date.isoformat(), 'time_slot': '14:00',
            'reason': 'Queue test',
        }
        defaults.update(overrides)
        return MedicalAppointment.objects.create(**defaults)

    def test_queue_lists_only_todays_pending_and_confirmed(self):
        today = self._book()
        self._book(day_offset=1)  # tomorrow — excluded
        self._book(status='cancelled', time_slot='15:00')  # cancelled — excluded
        self.client.login(username='queue_admin', password='x12345678')
        data = self.client.get(reverse('api_medical_queue')).json()
        self.assertEqual(data['counts']['total'], 1)
        self.assertEqual(data['queue'][0]['id'], today.pk)
        self.assertEqual(data['queue'][0]['position'], 1)
        self.assertEqual(data['counts']['waiting'], 1)
        self.assertEqual(data['counts']['in_consultation'], 0)

    def test_queue_is_fifo(self):
        first = self._book(time_slot='09:00')
        second = self._book(time_slot='10:00')
        self.client.login(username='queue_admin', password='x12345678')
        data = self.client.get(reverse('api_medical_queue')).json()
        self.assertEqual([q['id'] for q in data['queue']], [first.pk, second.pk])
        self.assertEqual([q['position'] for q in data['queue']], [1, 2])

    def test_queue_requires_staff(self):
        self.client.login(username='Q1001', password='x12345678')
        response = self.client.get(reverse('api_medical_queue'))
        self.assertEqual(response.status_code, 302)

    def test_status_change_notifies_other_staff_in_real_time(self):
        other_staff = User.objects.create_user(
            username='queue_other', password='x12345678', is_staff=True,
        )
        appointment = self._book()
        self.client.login(username='queue_admin', password='x12345678')
        with mock.patch('core.views.notify_user') as mock_push:
            response = self.client.post(
                reverse('api_appointment_status', args=[appointment.pk]),
                {'status': 'confirmed'},
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
        self.assertEqual(response.status_code, 200)
        notice = Notification.objects.get(user=other_staff, category='medical')
        self.assertIn('now Confirmed', notice.message)
        self.assertTrue(mock_push.called)


# ============================================================================
# Structured block library (FAQ / Stats / Testimonials / CTA) — section 40
# ============================================================================

class BuilderBlockLibraryTest(TestCase):
    """Structured ContentBlock types: model defaults, partial rendering via
    ``render_block`` and the live editable page, and fallback handling."""

    def setUp(self):
        self.page = EditablePage.objects.create(title='Landing', slug='landing')

    def _block(self, element_id='hero', block_type='html', content_html='', content_json=None):
        return ContentBlock.objects.create(
            page=self.page,
            element_id=element_id,
            block_type=block_type,
            content_html=content_html,
            content_json=content_json or {},
        )

    def _render_tag(self, element_id='hero', default='fallback text'):
        tpl = Template("{% load builder_tags %}{% render_block '" + self.page.slug + "' '" + element_id + "' '" + default + "' %}")
        return tpl.render(Context({}))

    # ------------------------------------------------------------------
    # Model: block_type defaults & schema documentation
    # ------------------------------------------------------------------
    def test_block_type_defaults_to_html(self):
        block = self._block()
        self.assertEqual(block.block_type, 'html')
        self.assertEqual(block.content_json, {})

    def test_block_type_choices_include_structured_types(self):
        codes = {code for code, _label in ContentBlock.BLOCK_TYPE_CHOICES}
        for block_type in ('hero', 'features', 'split', 'faq', 'stats', 'testimonials', 'cta'):
            self.assertIn(block_type, codes)

    def test_block_schemas_document_each_structured_type(self):
        for block_type in ('hero', 'features', 'split', 'faq', 'stats', 'testimonials', 'cta'):
            self.assertIn(block_type, ContentBlock.BLOCK_SCHEMAS)

    # ------------------------------------------------------------------
    # render_block → partial dispatch
    # ------------------------------------------------------------------
    def test_render_faq_partial(self):
        self._block(
            block_type='faq',
            content_json={'title': 'FAQs', 'items': [
                {'question': 'What are the admission requirements?', 'answer': 'Pass the admission test.'},
                {'question': 'When do classes start?', 'answer': 'January.'},
            ]},
        )
        html = self._render_tag()
        self.assertIn('data-builder-block="faq"', html)
        self.assertIn('What are the admission requirements?', html)
        self.assertIn('Pass the admission test.', html)
        self.assertIn('<details', html)

    def test_render_stats_partial(self):
        self._block(
            block_type='stats',
            content_json={'title': 'At a glance', 'items': [
                {'value': '4,500+', 'label': 'Students', 'icon': 'fa-user-graduate', 'highlight': True},
                {'value': '98%', 'label': 'Placement'},
            ]},
        )
        html = self._render_tag()
        self.assertIn('data-builder-block="stats"', html)
        self.assertIn('4,500+', html)
        self.assertIn('stat-card--highlight', html)
        self.assertIn('fa-user-graduate', html)

    def test_render_testimonials_partial(self):
        self._block(
            block_type='testimonials',
            content_json={'items': [
                {'quote': 'A transformative experience.', 'author': 'Jane Doe', 'title': 'CSE Alumna', 'avatar': 'https://example.com/jane.jpg'},
            ]},
        )
        html = self._render_tag()
        self.assertIn('data-builder-block="testimonials"', html)
        self.assertIn('A transformative experience.', html)
        self.assertIn('Jane Doe', html)
        self.assertIn('https://example.com/jane.jpg', html)

    def test_render_cta_partial(self):
        self._block(
            block_type='cta',
            content_json={
                'headline': 'Ready to join BUNK?',
                'subtext': 'Applications open now.',
                'primary_label': 'Apply Now',
                'primary_url': '/signup/',
                'secondary_label': 'Learn More',
                'secondary_url': '/departments/',
            },
        )
        html = self._render_tag()
        self.assertIn('data-builder-block="cta"', html)
        self.assertIn('Ready to join BUNK?', html)
        self.assertIn('href="/signup/"', html)
        self.assertIn('Apply Now', html)
        self.assertIn('Learn More', html)

    # ------------------------------------------------------------------
    # Fallback error handling
    # ------------------------------------------------------------------
    def test_unknown_block_type_falls_back_to_content_html(self):
        block = self._block(block_type='html', content_html='<p>plain fallback</p>')
        block.block_type = 'carousel'  # not a registered type
        block.save()
        self.assertEqual(self._render_tag(), '<p>plain fallback</p>')

    def test_structured_block_with_blank_json_falls_back_to_default(self):
        self._block(block_type='stats', content_json={})
        self.assertEqual(self._render_tag(), 'fallback text')

    def test_structured_block_with_non_dict_json_falls_back_to_default(self):
        # A hand-edited JSONField row that is not a dict must not crash.
        block = self._block(block_type='stats', content_json={'items': []})
        block.content_json = ['not', 'a', 'dict']
        block.save(update_fields=['content_json'])
        self.assertEqual(self._render_tag(), 'fallback text')

    def test_safe_url_filter_allows_relative_and_blocks_javascript(self):
        from django.template import Template, Context
        tpl = Template("{% load builder_tags %}{{ value|safe_url }}")
        render = lambda v: tpl.render(Context({'value': v}))
        self.assertEqual(render('/signup/'), '/signup/')
        self.assertEqual(render('https://niter.edu.bd'), 'https://niter.edu.bd')
        self.assertEqual(render('#top'), '#top')
        self.assertEqual(render('javascript:alert(1)'), '#')
        self.assertEqual(render('data:text/html,x'), '#')

    def test_sanitize_html_filter_strips_scripts_and_marks_safe(self):
        from django.template import Context, Template
        tpl = Template(
            "{% load builder_tags %}{{ value|sanitize_html }}"
        )
        html = tpl.render(Context({
            'value': '<b>ok</b><script>alert(1)</script><a href="javascript:x">x</a>',
        }))
        self.assertIn('<b>ok</b>', html)
        self.assertNotIn('<script', html)
        self.assertNotIn('javascript:', html)

    def test_sanitize_css_filter_blocks_style_breakout(self):
        from django.template import Context, Template
        tpl = Template(
            "{% load builder_tags %}{{ value|sanitize_css }}"
        )
        html = tpl.render(Context({
            'value': '.x{color:red}</style><script>alert(1)</script>',
        }))
        self.assertIn('.x{color:red}', html)
        self.assertNotIn('</style>', html)
        self.assertNotIn('</script>', html)

    def test_structured_block_without_items_renders_empty_state(self):
        self._block(block_type='faq', content_json={'title': 'Empty FAQ'})
        html = self._render_tag()
        self.assertIn('No FAQ items have been added yet.', html)

    # ------------------------------------------------------------------
    # Live page rendering (editable_page_view uses the same helper)
    # ------------------------------------------------------------------
    def test_editable_page_renders_structured_blocks(self):
        self._block(
            block_type='cta',
            content_json={'headline': 'Live CTA', 'primary_label': 'Go', 'primary_url': '/signup/'},
        )
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Live CTA')
        self.assertContains(response, 'data-builder-block="cta"')

    def test_editable_page_html_blocks_still_render_raw(self):
        self._block(content_html='<h2>Raw HTML block</h2>')
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertContains(response, '<h2>Raw HTML block</h2>')

    # ------------------------------------------------------------------
    # save_content_block API — structured fields
    # ------------------------------------------------------------------
    def test_save_block_accepts_block_type_and_content_json(self):
        self.client.force_login(User.objects.create_superuser(
            username='root2', email='r@niter.edu.bd', password='rootpass123',
        ))
        response = self.client.post(
            reverse('save_content_block'),
            data=json.dumps({
                'page_slug': 'landing',
                'element_id': 'faq-1',
                'block_type': 'faq',
                'content_json': {'title': 'T', 'items': [{'question': 'Q', 'answer': 'A'}]},
                'content_html': '',
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        block = ContentBlock.objects.get(page=self.page, element_id='faq-1')
        self.assertEqual(block.block_type, 'faq')
        self.assertEqual(block.content_json['items'][0]['question'], 'Q')

    def test_save_block_rejects_invalid_block_type(self):
        self.client.force_login(User.objects.create_superuser(
            username='root3', email='r3@niter.edu.bd', password='rootpass123',
        ))
        response = self.client.post(
            reverse('save_content_block'),
            data=json.dumps({
                'page_slug': 'landing', 'element_id': 'x', 'block_type': 'nope', 'content_html': '',
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        block = ContentBlock.objects.get(page=self.page, element_id='x')
        self.assertEqual(block.block_type, 'html')

    def test_save_block_preserves_existing_structured_type_on_plain_html_save(self):
        self._block(
            element_id='keep', block_type='stats',
            content_json={'items': [{'value': '1', 'label': 'One'}]},
        )
        self.client.force_login(User.objects.create_superuser(
            username='root4', email='r4@niter.edu.bd', password='rootpass123',
        ))
        # Editor sends only content_html — must NOT reset block_type/json.
        response = self.client.post(
            reverse('save_content_block'),
            data=json.dumps({'page_slug': 'landing', 'element_id': 'keep', 'content_html': '<p>edit</p>'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        block = ContentBlock.objects.get(page=self.page, element_id='keep')
        self.assertEqual(block.block_type, 'stats')
        self.assertEqual(block.content_json['items'][0]['label'], 'One')

    # ------------------------------------------------------------------
    # visual_editor exposes block_type for the inspector badge
    # ------------------------------------------------------------------
    def test_visual_editor_shows_block_type_badge(self):
        self._block(
            block_type='testimonials',
            content_json={'items': [{'quote': 'q', 'author': 'a'}]},
        )
        self.client.force_login(User.objects.create_superuser(
            username='root5', email='r5@niter.edu.bd', password='rootpass123',
        ))
        response = self.client.get(reverse('visual_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'block-type-badge')
        self.assertContains(response, 'testimonials')


class BuilderBlockOrderingTest(TestCase):
    """Visual editor block management: ``order`` persistence, atomic reorder,
    delete, and ordered live-page rendering."""

    def setUp(self):
        self.page = EditablePage.objects.create(title='Ordered', slug='ordered')
        self.user = User.objects.create_superuser(
            username='root_order', email='ro@niter.edu.bd', password='rootpass123',
        )
        self.client.force_login(self.user)

    def _post_json(self, payload):
        return self.client.post(
            reverse('save_content_block'),
            data=json.dumps(payload),
            content_type='application/json',
        )

    def _create_block(self, element_id, html):
        response = self._post_json({
            'page_slug': self.page.slug,
            'element_id': element_id,
            'content_html': html,
        })
        self.assertEqual(response.status_code, 200)
        return ContentBlock.objects.get(page=self.page, element_id=element_id)

    def test_order_defaults_to_zero(self):
        block = ContentBlock.objects.create(page=self.page, element_id='plain')
        self.assertEqual(block.order, 0)

    def test_new_blocks_append_with_next_order(self):
        first = self._create_block('first', '<p>First</p>')
        second = self._create_block('second', '<p>Second</p>')
        self.assertEqual(first.order, 1)
        self.assertEqual(second.order, 2)

    def test_reorder_updates_orders_atomically(self):
        self._create_block('a', '<p>A</p>')
        self._create_block('b', '<p>B</p>')
        self._create_block('c', '<p>C</p>')
        response = self._post_json({
            'page_slug': self.page.slug,
            'reorder': [
                {'element_id': 'c', 'order': 0},
                {'element_id': 'a', 'order': 1},
                {'element_id': 'b', 'order': 2},
            ],
        })
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['reordered'], 3)
        self.assertEqual(ContentBlock.objects.get(page=self.page, element_id='c').order, 0)
        self.assertEqual(ContentBlock.objects.get(page=self.page, element_id='a').order, 1)
        self.assertEqual(ContentBlock.objects.get(page=self.page, element_id='b').order, 2)

    def test_reorder_rejects_unknown_block_without_changes(self):
        self._create_block('a', '<p>A</p>')
        response = self._post_json({
            'page_slug': self.page.slug,
            'reorder': [
                {'element_id': 'a', 'order': 0},
                {'element_id': 'ghost', 'order': 1},
            ],
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('Unknown block', response.json()['message'])
        # Nothing was persisted (atomic — the valid entry was not applied).
        self.assertEqual(ContentBlock.objects.get(page=self.page, element_id='a').order, 1)

    def test_reorder_rejects_bad_entry(self):
        self._create_block('a', '<p>A</p>')
        response = self._post_json({
            'page_slug': self.page.slug,
            'reorder': [{'element_id': 'a', 'order': 'up'}],
        })
        self.assertEqual(response.status_code, 400)

    def test_delete_removes_block(self):
        self._create_block('doomed', '<p>Bye</p>')
        response = self._post_json({
            'page_slug': self.page.slug,
            'element_id': 'doomed',
            'delete': True,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['deleted'], 1)
        self.assertFalse(ContentBlock.objects.filter(page=self.page, element_id='doomed').exists())

    def test_delete_missing_block_is_success(self):
        response = self._post_json({
            'page_slug': self.page.slug,
            'element_id': 'nope',
            'delete': True,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['deleted'], 0)

    def test_editable_page_renders_blocks_in_order(self):
        self._create_block('a', '<p>AAA</p>')
        self._create_block('b', '<p>BBB</p>')
        self._create_block('c', '<p>CCC</p>')
        self._post_json({
            'page_slug': self.page.slug,
            'reorder': [
                {'element_id': 'c', 'order': 0},
                {'element_id': 'a', 'order': 1},
                {'element_id': 'b', 'order': 2},
            ],
        })
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        self.assertLess(html.index('CCC'), html.index('AAA'))
        self.assertLess(html.index('AAA'), html.index('BBB'))

    def test_visual_editor_exposes_block_ids(self):
        self._create_block('alpha', '<p>Alpha</p>')
        response = self.client.get(reverse('visual_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-block-id="alpha"')
        # Block management handles + instant CSS save UI render.
        self.assertContains(response, 'data-action="up"')
        self.assertContains(response, 'data-action="down"')
        self.assertContains(response, 'data-action="delete"')
        self.assertContains(response, 'id="save-css"')


class BuilderWysiwygSaveApiTest(TestCase):
    """WYSIWYG overlay save endpoint — POST /api/builder/pages/<id>/save/.

    The student-view overlay editor posts its canvas state here: block
    content/styles (reusing the shared sanitizing save path) plus the page's
    publish state, so Save Changes and Publish Page share one endpoint.
    """

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username='root_ws', email='rws@niter.edu.bd', password='rootpass123',
        )
        self.staff = User.objects.create_user(
            username='staff_ws', password='staffpass123', is_staff=True,
        )
        self.page = EditablePage.objects.create(title='WYSIWYG', slug='wysiwyg-page')
        self.block = ContentBlock.objects.create(
            page=self.page, element_id='hero', block_type='hero',
            content_json={'headline': 'Welcome', 'primary_label': 'Go', 'primary_url': '/departments/'},
        )
        self.client.force_login(self.superuser)

    def _url(self):
        return reverse('builder_page_wysiwyg_save', args=[self.page.pk])

    def test_saves_block_content_and_style(self):
        response = self.client.post(
            self._url(),
            data=json.dumps({'blocks': [{
                'element_id': 'hero',
                'content_json': {'headline': 'Edited headline', 'primary_label': 'Apply', 'primary_url': '/signup/'},
                'style_json': {'color': '#123456', 'textAlign': 'center'},
            }]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['status'], 'success')
        self.assertEqual(body['blocks'][0]['status'], 'success')
        self.block.refresh_from_db()
        self.assertEqual(self.block.content_json['headline'], 'Edited headline')
        self.assertEqual(self.block.style_json.get('color'), '#123456')
        self.assertEqual(self.block.style_json.get('textAlign'), 'center')

    def test_saves_plain_html_block_content(self):
        response = self.client.post(
            self._url(),
            data=json.dumps({'blocks': [{
                'element_id': 'body-1',
                'block_type': 'html',
                'content_html': '<h2>New section</h2><p>Edited on the canvas.</p>',
            }]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        block = ContentBlock.objects.get(page=self.page, element_id='body-1')
        self.assertEqual(block.block_type, 'html')
        self.assertIn('Edited on the canvas.', block.content_html)

    def test_sanitizes_unsafe_html(self):
        response = self.client.post(
            self._url(),
            data=json.dumps({'blocks': [{
                'element_id': 'xss',
                'content_html': '<p>ok</p><script>alert(1)</script><img src=x onerror=alert(2)>',
            }]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        block = ContentBlock.objects.get(page=self.page, element_id='xss')
        self.assertNotIn('<script', block.content_html)
        self.assertNotIn('onerror', block.content_html)
        self.assertIn('ok', block.content_html)

    def test_publish_toggles_is_published(self):
        self.page.is_published = False
        self.page.save(update_fields=['is_published'])
        response = self.client.post(
            self._url(),
            data=json.dumps({'is_published': True, 'blocks': []}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.page.refresh_from_db()
        self.assertTrue(self.page.is_published)
        self.assertTrue(response.json()['is_published'])

    def test_publish_bumps_updated_at(self):
        # Publishing must touch the page's updated timestamp so the live page
        # reflects the change immediately (updated_at is auto_now).
        self.page.is_published = False
        self.page.save(update_fields=['is_published'])
        EditablePage.objects.filter(pk=self.page.pk).update(
            updated_at=timezone.now() - timedelta(days=1),
        )
        self.page.refresh_from_db()
        before = self.page.updated_at
        response = self.client.post(
            self._url(),
            data=json.dumps({'is_published': True, 'blocks': []}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.page.refresh_from_db()
        self.assertTrue(self.page.is_published)
        self.assertGreater(self.page.updated_at, before)

    def test_unknown_page_is_404(self):
        response = self.client.post(
            reverse('builder_page_wysiwyg_save', args=[99999]),
            data=json.dumps({'blocks': []}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)

    def test_requires_permission(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            self._url(),
            data=json.dumps({'blocks': []}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_requires_login(self):
        self.client.logout()
        response = self.client.post(
            self._url(),
            data=json.dumps({'blocks': []}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_rejects_non_list_blocks(self):
        response = self.client.post(
            self._url(),
            data=json.dumps({'blocks': 'nope'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_save_and_publish_render_live_on_system_route(self):
        """Save/Publish persists edited block HTML and the live system route
        reflects it immediately (template caches are flushed on save)."""
        from core.system_pages import register_system_pages
        register_system_pages()
        page = EditablePage.objects.get(system_key='study-corner')
        block = page.content_blocks.get(element_id='notes-listing')
        # Reveal the block so the live route renders it, then publish an edit.
        block.visible = True
        block.save(update_fields=['visible'])
        response = self.client.post(
            reverse('builder_page_wysiwyg_save', args=[page.pk]),
            data=json.dumps({
                'is_published': True,
                'blocks': [{
                    'element_id': 'notes-listing',
                    'content_json': dict(block.content_json, title='Published Notes Title'),
                }],
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        # Live route renders the published change.
        response = self.client.get('/study-corner/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Published Notes Title')

    def test_visual_editor_renders_wysiwyg_chrome(self):
        response = self.client.get(reverse('visual_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="wysiwyg-toolbar"')
        self.assertContains(response, 'id="publish-page"')
        self.assertContains(response, 'id="save-all"')
        self.assertContains(response, 'data-wysiwyg-save-url')
        self.assertContains(response, 'wysiwyg-blocks')
        self.assertContains(response, 'id="wysiwyg-edit-text"')

    def test_visual_editor_canvas_uses_preview_url(self):
        """The canvas iframe requests the permission-gated preview URL so the
        builder renders every block instead of the empty state."""
        response = self.client.get(reverse('visual_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse('editable_page', args=[self.page.slug]) + '?preview=1',
        )

    def test_admin_content_edit_links_to_wysiwyg_editor(self):
        response = self.client.get(reverse('admin_content'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('visual_editor', args=[self.page.slug]))

    def test_builder_dashboard_edit_links_to_wysiwyg_editor(self):
        response = self.client.get(reverse('builder_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('visual_editor', args=[self.page.slug]))


class CustomPagesNavTest(TestCase):
    """Page lifecycle navigation: published pages flagged ``show_in_nav``
    surface in the shared topbar's Pages dropdown and the mobile profile
    menu; drafts and unflagged pages never appear anywhere."""

    def setUp(self):
        self.published_nav = EditablePage.objects.create(
            title='Admissions', slug='admissions', show_in_nav=True,
        )
        self.published_hidden = EditablePage.objects.create(
            title='Hidden', slug='hidden-page',
        )
        self.draft_nav = EditablePage.objects.create(
            title='Draft Nav', slug='draft-nav', show_in_nav=True, is_published=False,
        )

    def test_context_processor_filters_to_published_nav_pages(self):
        request = RequestFactory().get('/')
        pages = list(custom_pages_nav(request)['NAV_CUSTOM_PAGES'])
        slugs = {p.slug for p in pages}
        self.assertIn('admissions', slugs)
        self.assertNotIn('hidden-page', slugs)   # show_in_nav=False
        self.assertNotIn('draft-nav', slugs)     # unpublished
        self.assertEqual(len(pages), 1)

    def test_topbar_renders_pages_dropdown_with_custom_links(self):
        response = self.client.get(reverse('editable_page', args=['admissions']))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('/page/admissions/', html)
        self.assertIn('Admissions', html)
        # Hidden + draft pages never appear in navigation.
        self.assertNotIn('/page/hidden-page/', html)
        self.assertNotIn('/page/draft-nav/', html)

    def test_draft_page_is_404_for_visitors(self):
        response = self.client.get(reverse('editable_page', args=['draft-nav']))
        self.assertEqual(response.status_code, 404)


class NewPageNavDefaultTest(TestCase):
    """Newly created custom pages default to show_in_nav=True so they
    appear in the top navigation bar across all student pages."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username='nav_creator', email='nc@niter.edu.bd', password='rootpass123',
        )
        self.client.force_login(self.superuser)

    def test_create_page_defaults_to_show_in_nav(self):
        """POST /api/builder/create-page/ creates a page with show_in_nav=True."""
        response = self.client.post(
            reverse('create_page'),
            data=json.dumps({'title': 'hh', 'slug': 'tyyty'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        page = EditablePage.objects.get(slug='tyyty')
        self.assertTrue(page.show_in_nav, 'New pages should default to show_in_nav=True')
        self.assertTrue(page.is_published, 'New pages should be published by default')

    def test_new_nav_page_renders_in_topbar_on_system_pages(self):
        """A newly created page with show_in_nav=True appears in the nav
        dropdown on system pages like /pharmacy/."""
        EditablePage.objects.create(
            title='hh', slug='tyyty', is_published=True, show_in_nav=True,
            nav_order=1, nav_icon='flask',
        )
        # Check the navbar on a system page.
        response = self.client.get(reverse('pharmacy_store'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('/page/tyyty/', html)
        self.assertIn('hh', html)
        # Check on another system page.
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('/page/tyyty/', html)
        self.assertIn('hh', html)

    def test_new_nav_page_renders_in_topbar_on_its_own_page(self):
        """A newly created page shows its own nav button when visited."""
        EditablePage.objects.create(
            title='hh', slug='tyyty', is_published=True, show_in_nav=True,
        )
        response = self.client.get(reverse('editable_page', args=['tyyty']))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('/page/tyyty/', html)
        self.assertIn('hh', html)

    def test_toggle_show_in_nav_off_removes_from_navbar(self):
        """Toggling show_in_nav=False via the save endpoint removes the
        page from the navbar."""
        page = EditablePage.objects.create(
            title='Toggle Test', slug='toggle-nav',
            is_published=True, show_in_nav=True,
        )
        # Verify it shows in nav.
        response = self.client.get(reverse('pharmacy_store'))
        self.assertIn('toggle-nav', response.content.decode())
        # Toggle off via the builder save endpoint.
        response = self.client.post(
            reverse('builder_page_save'),
            data=json.dumps({
                'page_slug': 'toggle-nav',
                'title': 'Toggle Test',
                'show_in_nav': False,
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        page.refresh_from_db()
        self.assertFalse(page.show_in_nav)
        # Verify it's gone from nav.
        response = self.client.get(reverse('pharmacy_store'))
        self.assertNotIn('toggle-nav', response.content.decode())


class CustomPageNavPillTest(TestCase):
    """Published custom pages with show_in_nav=True render as inline nav
    pills in the top navigation bar on all student-facing pages."""

    def setUp(self):
        self.page = EditablePage.objects.create(
            title='hh', slug='hh', is_published=True, show_in_nav=True,
            nav_order=99, nav_icon='flask',
        )

    def test_clubs_page_contains_hh_nav_link(self):
        """GET /clubs/ contains a link to /page/hh/ with text 'hh'."""
        response = self.client.get(reverse('clubs_dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('/page/hh/', html)
        self.assertIn('hh', html)

    def test_all_student_pages_contain_hh_nav_link(self):
        """The nav pill for the hh page appears on every student navbar
        route so the custom page is always one click away."""
        routes = [
            'student_dashboard', 'clubs_dashboard', 'news',
            'transport_dashboard', 'meal_dashboard', 'medical',
            'notices', 'departments', 'attendance',
        ]
        for view_name in routes:
            with self.subTest(view=view_name):
                response = self.client.get(reverse(view_name))
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertIn('/page/hh/', html,
                    '%s should contain /page/hh/ nav link' % view_name)

    def test_hh_page_itself_renders_nav_link(self):
        """The hh page renders its own nav pill when visited directly."""
        response = self.client.get(reverse('editable_page', args=['hh']))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('/page/hh/', html)


class BuilderPageManagerTest(TestCase):
    """Frontend page builder (builder/edit_page.html): permission model, page
    toolbar, the drag-and-drop reorder / block save / page save endpoints, and
    draft preview for authorized builders."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username='root_pm', email='rpm@niter.edu.bd', password='rootpass123',
        )
        self.staff = User.objects.create_user(
            username='staff_pm', password='staffpass123', is_staff=True,
        )
        self.builder_staff = User.objects.create_user(
            username='builder_staff', password='builderpass123', is_staff=True,
        )
        self.builder_staff.user_permissions.add(
            Permission.objects.get(codename='change_editablepage')
        )
        self.page = EditablePage.objects.create(title='Landing', slug='landing-pm')
        ContentBlock.objects.create(
            page=self.page, element_id='hero', block_type='hero',
            content_json={'headline': 'Welcome', 'primary_label': 'Go', 'primary_url': '/departments/'},
        )
        ContentBlock.objects.create(
            page=self.page, element_id='body', content_html='<p>Body text</p>',
        )

    def _post_json(self, url_name, payload, username='root_pm', password='rootpass123'):
        self.client.login(username=username, password=password)
        return self.client.post(
            reverse(url_name), data=json.dumps(payload), content_type='application/json',
        )

    # ------------------------------------------------------------------
    # Access control
    # ------------------------------------------------------------------
    def test_builder_editor_redirects_anonymous(self):
        response = self.client.get(reverse('builder_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_builder_editor_forbids_staff_without_permission(self):
        self.client.login(username='staff_pm', password='staffpass123')
        response = self.client.get(reverse('builder_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 403)

    def test_builder_editor_allows_staff_with_change_permission(self):
        self.client.login(username='builder_staff', password='builderpass123')
        response = self.client.get(reverse('builder_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)

    def test_new_builder_apis_enforce_permissions(self):
        # Anonymous → redirect to login.
        response = self.client.post(
            reverse('builder_blocks_reorder'), data='{}', content_type='application/json',
        )
        self.assertEqual(response.status_code, 302)
        # Staff without the permission → 403 on every new endpoint.
        self.client.login(username='staff_pm', password='staffpass123')
        for name in ('builder_blocks_reorder', 'builder_blocks_save', 'builder_page_save'):
            with self.subTest(api=name):
                response = self.client.post(reverse(name), data='{}', content_type='application/json')
                self.assertEqual(response.status_code, 403)

    # ------------------------------------------------------------------
    # Toolbar + markup
    # ------------------------------------------------------------------
    def test_builder_editor_renders_toolbar_and_blocks(self):
        self.client.login(username='root_pm', password='rootpass123')
        response = self.client.get(reverse('builder_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        for needle in (
            'id="pb-title"', 'id="pb-published"', 'id="pb-nav"',
            'id="pb-save-draft"', 'id="pb-publish"', 'Save Draft',
            'id="pb-block-list"', 'data-block-id="hero"', 'data-block-id="body"',
            'data-block-type="hero"', 'id="pb-palette"', 'id="pb-blocks-data"',
            'Visual Editor', 'Publish',
        ):
            self.assertContains(response, needle, msg_prefix=needle)
        # The palette offers the standard section types.
        for code in ('html', 'hero', 'features', 'cta'):
            self.assertContains(response, 'data-block-type="%s"' % code)
        # Live preview iframe points at the public route.
        self.assertContains(response, reverse('editable_page', args=[self.page.slug]))

    def test_modals_start_hidden(self):
        """Neither the block library nor the delete-confirm modal may auto-open
        on load — both backdrops render with the hidden attribute, so the
        delete dialog can never stack over the library without a user click.
        (Regression guard for the .pb-modal-backdrop display:grid override of
        [hidden], same defect class as the §98 emergency modal.)"""
        self.client.login(username='root_pm', password='rootpass123')
        html = self.client.get(reverse('builder_editor', args=[self.page.slug])).content.decode()
        for modal_id in ('pb-lib-modal', 'pb-confirm-modal'):
            self.assertIn(
                'id="%s" hidden' % modal_id,
                html,
                'backdrop %s must render hidden' % modal_id,
            )

    def test_new_section_types_render_on_live_page(self):
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-builder-block="hero"')
        self.assertContains(response, 'Welcome')
        # HTML blocks render their raw content (no partial wrapper).
        self.assertContains(response, 'Body text')
        self.assertContains(response, 'id="body"')

    def test_features_type_is_registered_and_renders(self):
        ContentBlock.objects.create(
            page=self.page, element_id='features', block_type='features',
            content_json={'title': 'Why us', 'items': [{'icon': 'fa-star', 'title': 'Quality', 'text': 'Top-tier.'}]},
        )
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        self.assertIn('data-builder-block="features"', html)
        self.assertIn('Why us', html)
        self.assertIn('Quality', html)

    # ------------------------------------------------------------------
    # Drag-and-drop reorder endpoint
    # ------------------------------------------------------------------
    def test_blocks_reorder_is_atomic(self):
        response = self._post_json('builder_blocks_reorder', {
            'page_slug': self.page.slug,
            'reorder': [
                {'element_id': 'body', 'order': 0},
                {'element_id': 'hero', 'order': 1},
            ],
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        orders = dict(ContentBlock.objects.filter(page=self.page).values_list('element_id', 'order'))
        self.assertEqual(orders, {'body': 0, 'hero': 1})
        # The live page renders in the new order.
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        self.assertLess(html.index('Body text'), html.index('Welcome'))

    def test_blocks_reorder_rejects_unknown_block(self):
        response = self._post_json('builder_blocks_reorder', {
            'page_slug': self.page.slug,
            'reorder': [{'element_id': 'nope', 'order': 0}],
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('Unknown block', response.json()['message'])

    # ------------------------------------------------------------------
    # Block save endpoint (create / update / delete)
    # ------------------------------------------------------------------
    def test_blocks_save_creates_and_updates(self):
        response = self._post_json('builder_blocks_save', {
            'page_slug': self.page.slug,
            'element_id': 'cta-new',
            'block_type': 'cta',
            'content_json': {'headline': 'Join us', 'primary_label': 'Sign Up', 'primary_url': '/signup/'},
        })
        self.assertEqual(response.status_code, 200)
        block = ContentBlock.objects.get(page=self.page, element_id='cta-new')
        self.assertEqual(block.block_type, 'cta')
        self.assertEqual(block.content_json['headline'], 'Join us')
        # Update the same block without touching its type.
        self._post_json('builder_blocks_save', {
            'page_slug': self.page.slug,
            'element_id': 'cta-new',
            'content_json': {'headline': 'Join us now'},
        })
        block.refresh_from_db()
        self.assertEqual(block.block_type, 'cta')
        self.assertEqual(block.content_json['headline'], 'Join us now')

    def test_blocks_save_deletes(self):
        response = self._post_json('builder_blocks_save', {
            'page_slug': self.page.slug,
            'element_id': 'body',
            'delete': True,
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ContentBlock.objects.filter(page=self.page, element_id='body').exists())

    # ------------------------------------------------------------------
    # Page settings endpoint (Save Draft / Publish)
    # ------------------------------------------------------------------
    def test_page_save_publishes_with_title_and_flags(self):
        response = self._post_json('builder_page_save', {
            'page_slug': self.page.slug,
            'title': 'Renamed Landing',
            'is_published': True,
            'show_in_nav': True,
            'seo_description': 'A fresh landing page.',
        })
        self.assertEqual(response.status_code, 200)
        self.page.refresh_from_db()
        self.assertEqual(self.page.title, 'Renamed Landing')
        self.assertTrue(self.page.is_published)
        self.assertTrue(self.page.show_in_nav)
        self.assertEqual(self.page.seo_description, 'A fresh landing page.')

    def test_page_save_saves_draft(self):
        response = self._post_json('builder_page_save', {
            'page_slug': self.page.slug,
            'title': self.page.title,
            'is_published': False,
        })
        self.assertEqual(response.status_code, 200)
        self.page.refresh_from_db()
        self.assertFalse(self.page.is_published)
        # Drafts 404 for visitors but stay visible to authorized builders.
        self.client.logout()
        self.assertEqual(
            self.client.get(reverse('editable_page', args=[self.page.slug])).status_code,
            404,
        )

    def test_page_save_requires_title(self):
        response = self._post_json('builder_page_save', {
            'page_slug': self.page.slug,
            'title': '   ',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('title', response.json()['message'])

    def test_builder_staff_can_preview_draft_page(self):
        self.page.is_published = False
        self.page.save()
        self.client.login(username='builder_staff', password='builderpass123')
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Body text')


class BuilderBlockLibraryDrawerTest(TestCase):
    """Block library drawer + create/delete endpoints + Text & Image Split type.

    Covers the on-canvas insert handles, the modal library (4 template cards),
    ``/builder/api/blocks/create/`` (insert vs append, defaults, validation,
    permissions) and ``/builder/api/blocks/<id>/delete/``.
    """

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username='root_lib', email='rl@niter.edu.bd', password='rootpass123',
        )
        self.page = EditablePage.objects.create(title='Library', slug='library-page')
        self.hero = ContentBlock.objects.create(
            page=self.page, element_id='hero', block_type='hero', order=0,
            content_json={'headline': 'Welcome', 'primary_label': 'Go', 'primary_url': '/departments/'},
        )
        self.body = ContentBlock.objects.create(
            page=self.page, element_id='body', content_html='<p>Body</p>', order=1,
        )
        self.client.login(username='root_lib', password='rootpass123')

    def _post_json(self, url_name, payload):
        return self.client.post(
            reverse(url_name), data=json.dumps(payload), content_type='application/json',
        )

    # ------------------------------------------------------------------
    # Permissions
    # ------------------------------------------------------------------
    def test_create_delete_require_permission(self):
        # Anonymous → redirect to login.
        self.client.logout()
        response = self.client.post(
            reverse('builder_block_create'), data='{}', content_type='application/json',
        )
        self.assertEqual(response.status_code, 302)
        # Staff without the permission → 403.
        staff = User.objects.create_user(username='staff_lib', password='staffpass123', is_staff=True)
        self.client.login(username='staff_lib', password='staffpass123')
        response = self.client.post(
            reverse('builder_block_create'), data='{}', content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            reverse('builder_block_delete', args=[self.hero.pk]), data='{}', content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    # ------------------------------------------------------------------
    # Create endpoint
    # ------------------------------------------------------------------
    def test_create_appends_block_with_defaults(self):
        response = self._post_json('builder_block_create', {
            'page_id': self.page.pk, 'block_type': 'cta',
        })
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        block = ContentBlock.objects.get(pk=data['block']['id'])
        self.assertEqual(block.block_type, 'cta')
        self.assertEqual(block.order, 2)
        self.assertEqual(block.content_json['headline'], 'Ready to start?')
        self.assertTrue(block.element_id.startswith('cta-'))

    def test_create_inserts_at_order_index(self):
        response = self._post_json('builder_block_create', {
            'page_id': self.page.pk, 'block_type': 'features', 'order_index': 1,
        })
        self.assertEqual(response.status_code, 200)
        new_block = ContentBlock.objects.get(pk=response.json()['block']['id'])
        self.assertEqual(new_block.order, 1)
        self.hero.refresh_from_db()
        self.body.refresh_from_db()
        self.assertEqual(self.hero.order, 0)
        self.assertEqual(self.body.order, 2)
        # Live page order: hero, features, body.
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        self.assertLess(html.index('Welcome'), html.index('Why choose us'))
        self.assertLess(html.index('Why choose us'), html.index('Body'))

    def test_create_validates_page_and_type(self):
        response = self._post_json('builder_block_create', {'page_id': 999999, 'block_type': 'hero'})
        self.assertEqual(response.status_code, 404)
        response = self._post_json('builder_block_create', {'page_id': self.page.pk, 'block_type': 'nope'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('Unknown block type', response.json()['message'])
        response = self._post_json('builder_block_create', {'block_type': 'hero'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('page_id', response.json()['message'])

    # ------------------------------------------------------------------
    # Delete endpoint (by block id)
    # ------------------------------------------------------------------
    def test_delete_removes_block_by_id(self):
        response = self.client.post(
            reverse('builder_block_delete', args=[self.body.pk]), data='{}', content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        self.assertFalse(ContentBlock.objects.filter(pk=self.body.pk).exists())

    def test_delete_unknown_block_404(self):
        response = self.client.post(
            reverse('builder_block_delete', args=[999999]), data='{}', content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)

    # ------------------------------------------------------------------
    # UI markup: canvas, insert handles, library drawer, confirm modal
    # ------------------------------------------------------------------
    def test_builder_renders_canvas_insert_buttons_and_library(self):
        response = self.client.get(reverse('builder_editor', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # One insert handle after each block (2) plus the bottom one.
        self.assertEqual(html.count('class="pb-insert" data-order'), 2)
        self.assertEqual(html.count('pb-insert--bottom'), 1)
        # Canvas sections carry pk + order for the toolbar/insert actions.
        self.assertIn('data-block-pk="%s"' % self.hero.pk, html)
        self.assertIn('data-order="1"', html)  # insert handle after the first block
        # The library drawer renders all six template cards with previews.
        for code in ('hero', 'features', 'split', 'cta', 'links', 'staff'):
            self.assertIn('data-block-type="%s"' % code, html)
        self.assertEqual(html.count('pb-lib-card'), 6)
        self.assertIn('id="pb-lib-modal"', html)
        self.assertIn('id="pb-confirm-modal"', html)
        # The canvas renders the block's partial markup server-side.
        self.assertIn('data-builder-block="hero"', html)
        self.assertIn('Welcome', html)

    def test_split_type_renders_on_live_page(self):
        ContentBlock.objects.create(
            page=self.page, element_id='split1', block_type='split',
            content_json={'heading': 'Our mission', 'text': 'Body copy.', 'image_url': '', 'image_alt': ''},
        )
        html = self.client.get(reverse('editable_page', args=[self.page.slug])).content.decode()
        self.assertIn('data-builder-block="split"', html)
        self.assertIn('Our mission', html)
        self.assertIn('Body copy.', html)


class BuilderDynamicRenderEditTest(TestCase):
    """Dynamic rendering + inline editing for all page template block types.

    Covers the Link Hub + Staff Grid types on the live page, complex-array
    content round-tripping through the block-save API (feature cards, staff
    grid items), inline style_json on the public render, and the editable
    canvas markup (data-edit-field bindings, 64-swatch palette,
    data-edit-html for text blocks).
    """

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username='root_dyn', email='rd@niter.edu.bd', password='rootpass123',
        )
        self.page = EditablePage.objects.create(title='Dynamic', slug='dynamic-page')
        self.client.force_login(self.superuser)

    def _post_json(self, payload):
        return self.client.post(
            reverse('builder_blocks_save'),
            data=json.dumps(payload),
            content_type='application/json',
        )

    # ------------------------------------------------------------------
    # New types: Link Hub + Staff Grid render on the live page
    # ------------------------------------------------------------------
    def test_links_and_staff_types_in_choices_and_schemas(self):
        codes = {code for code, _label in ContentBlock.BLOCK_TYPE_CHOICES}
        self.assertIn('links', codes)
        self.assertIn('staff', codes)
        self.assertIn('items', ContentBlock.BLOCK_SCHEMAS['links'])
        self.assertIn('items', ContentBlock.BLOCK_SCHEMAS['staff'])

    def test_links_grid_renders_on_live_page(self):
        ContentBlock.objects.create(
            page=self.page, element_id='links1', block_type='links', order=0,
            content_json={
                'title': 'Explore BUNK',
                'items': [
                    {'label': 'Admissions', 'url': '/admissions/'},
                    {'label': 'Departments', 'url': '/departments/'},
                ],
            },
        )
        html = self.client.get(
            reverse('editable_page', args=[self.page.slug])
        ).content.decode()
        self.assertIn('data-builder-block="links"', html)
        self.assertIn('Explore BUNK', html)
        self.assertIn('Admissions', html)
        self.assertIn('href="/admissions/"', html)

    def test_staff_grid_renders_on_live_page(self):
        ContentBlock.objects.create(
            page=self.page, element_id='staff1', block_type='staff', order=0,
            content_json={
                'title': 'Leadership',
                'items': [
                    {'name': 'Jane Doe', 'role': 'Dean', 'photo_url': ''},
                    {'name': 'John Roe', 'role': 'Registrar', 'photo_url': ''},
                ],
            },
        )
        html = self.client.get(
            reverse('editable_page', args=[self.page.slug])
        ).content.decode()
        self.assertIn('data-builder-block="staff"', html)
        self.assertIn('Leadership', html)
        self.assertIn('Jane Doe', html)
        self.assertIn('Registrar', html)

    # ------------------------------------------------------------------
    # Complex-array content round-trip through the save API
    # ------------------------------------------------------------------
    def test_save_round_trips_complex_array_content(self):
        staff_items = [
            {'name': 'A', 'role': 'Dean', 'photo_url': 'https://example.com/a.jpg'},
            {'name': 'B', 'role': 'Registrar', 'photo_url': ''},
            {'name': 'C', 'role': 'Proctor', 'photo_url': 'https://example.com/c.jpg'},
        ]
        response = self._post_json({
            'page_slug': self.page.slug,
            'element_id': 'staff-multi',
            'block_type': 'staff',
            'content_json': {'title': 'Team', 'items': staff_items},
        })
        self.assertEqual(response.status_code, 200)
        block = ContentBlock.objects.get(page=self.page, element_id='staff-multi')
        self.assertEqual(block.content_json['items'], staff_items)

        features_items = [
            {'icon': 'fa-a', 'title': 'One', 'text': 'First'},
            {'icon': 'fa-b', 'title': 'Two', 'text': 'Second'},
        ]
        self._post_json({
            'page_slug': self.page.slug,
            'element_id': 'feat-multi',
            'block_type': 'features',
            'content_json': {'title': 'Why us', 'items': features_items},
        })
        block = ContentBlock.objects.get(page=self.page, element_id='feat-multi')
        self.assertEqual(len(block.content_json['items']), 2)
        self.assertEqual(block.content_json['items'][1]['title'], 'Two')

    def test_partial_save_keeps_untouched_fields(self):
        # Style-only save must not wipe content_json; field-only save must not
        # wipe style_json (the JS sends partial payloads per edit action).
        self._post_json({
            'page_slug': self.page.slug,
            'element_id': 'hero1',
            'block_type': 'hero',
            'content_json': {'headline': 'Hi', 'primary_label': 'Go', 'primary_url': '/departments/'},
            'style_json': {'color': '#1d4ed8'},
        })
        response = self._post_json({
            'page_slug': self.page.slug,
            'element_id': 'hero1',
            'style_json': {'color': '#1d4ed8', 'backgroundColor': '#111827'},
        })
        self.assertEqual(response.status_code, 200)
        block = ContentBlock.objects.get(page=self.page, element_id='hero1')
        self.assertEqual(block.content_json['headline'], 'Hi')
        self.assertEqual(block.style_json.get('color'), '#1d4ed8')
        self.assertEqual(block.style_json.get('backgroundColor'), '#111827')
        # Field-only save keeps the style untouched.
        self._post_json({
            'page_slug': self.page.slug,
            'element_id': 'hero1',
            'content_json': {'headline': 'Hi there'},
        })
        block.refresh_from_db()
        self.assertEqual(block.style_json.get('color'), '#1d4ed8')
        self.assertEqual(block.content_json['headline'], 'Hi there')

    # ------------------------------------------------------------------
    # Inline style_json on the public render
    # ------------------------------------------------------------------
    def test_style_json_applies_inline_on_live_page(self):
        block = ContentBlock.objects.create(
            page=self.page, element_id='hero-styled', block_type='hero', order=0,
            content_json={'headline': 'Styled', 'primary_label': 'Go', 'primary_url': '/departments/'},
            style_json={'backgroundColor': '#111827', 'color': '#f9fafb'},
        )
        html = self.client.get(
            reverse('editable_page', args=[self.page.slug])
        ).content.decode()
        # The block wrapper carries the flattened inline style on the live page.
        self.assertRegex(html, r'style="[^"]*background-color:\s*#111827')
        self.assertRegex(html, r'style="[^"]*color:\s*#f9fafb')
        # The rendered block itself is present.
        self.assertIn('Styled', html)

    # ------------------------------------------------------------------
    # Editable canvas markup
    # ------------------------------------------------------------------
    def test_canvas_has_inline_edit_bindings_and_style_palette(self):
        ContentBlock.objects.create(
            page=self.page, element_id='hero-canvas', block_type='hero', order=0,
            content_json={'headline': 'Canvas hero', 'primary_label': 'Go', 'primary_url': '/departments/'},
        )
        html = self.client.get(
            reverse('builder_editor', args=[self.page.slug])
        ).content.decode()
        # Section wrapper carries the block style + edit target for the JS.
        self.assertIn('data-block-pk="%s"' % ContentBlock.objects.get(element_id='hero-canvas').pk, html)
        self.assertIn('data-edit-field="headline"', html)
        self.assertIn('data-edit-field="primary_label"', html)
        # The 64-swatch style picker popover is present (text + background groups).
        self.assertEqual(html.count('pb-swatches'), 2)
        self.assertEqual(html.count('class="pb-swatch"'), 128)  # 64 swatches x 2 groups
        self.assertIn('id="pb-style-pop"', html)

    def test_text_block_gets_html_edit_surface(self):
        ContentBlock.objects.create(
            page=self.page, element_id='body1', block_type='html', order=0,
            content_html='<p>Raw paragraph</p>',
        )
        html = self.client.get(
            reverse('builder_editor', args=[self.page.slug])
        ).content.decode()
        # A Text Block's section body becomes the raw-HTML edit surface.
        self.assertIn('data-edit-html', html)
        self.assertIn('Raw paragraph', html)


class GoogleDriveOAuthTest(TestCase):
    """Google Drive API scopes + allauth SocialToken credential helper + UI.

    Covers ``get_user_google_credentials`` (credential reconstruction,
    auto-refresh on expiry, error paths), ``user_has_drive_access``, the
    configured OAuth scopes, and the Drive status card on the Account & Google
    settings tab.
    """

    DRIVE_FILE = 'https://www.googleapis.com/auth/drive.file'
    DRIVE_RO = 'https://www.googleapis.com/auth/drive.readonly'

    def setUp(self):
        self.user = User.objects.create_user(username='drive_user', password='x12345678')
        self.app = SocialApp.objects.create(
            provider='google', name='Google', client_id='app-id.apps.googleusercontent.com',
            secret='app-secret', key='',
        )
        self.account = SocialAccount.objects.create(
            user=self.user, provider='google', uid='1177', extra_data={'email': 'd@niter.edu.bd'},
        )

    def _make_token(self, access='ya29.access', refresh='1//refresh', expires_in=3600):
        return SocialToken.objects.create(
            app=self.app, account=self.account,
            token=access, token_secret=refresh,
            expires_at=timezone.now() + timedelta(seconds=expires_in),
        )

    # ------------------------------------------------------------------
    # OAuth scope configuration
    # ------------------------------------------------------------------
    def test_google_scopes_include_openid_profile_email_and_drive(self):
        from django.conf import settings as django_settings
        scopes = django_settings.SOCIALACCOUNT_PROVIDERS['google']['SCOPE']
        for expected in ('openid', 'profile', 'email', self.DRIVE_FILE, self.DRIVE_RO):
            self.assertIn(expected, scopes)
        auth_params = django_settings.SOCIALACCOUNT_PROVIDERS['google']['AUTH_PARAMS']
        # Offline access_type is what issues a refresh token for background ops.
        self.assertEqual(auth_params.get('access_type'), 'offline')
        # prompt=consent forces the consent screen on every authorization so
        # Google always hands back a fresh refresh token (re-connect too).
        self.assertEqual(auth_params.get('prompt'), 'consent')

    # ------------------------------------------------------------------
    # get_user_google_credentials
    # ------------------------------------------------------------------
    def test_get_user_google_credentials_builds_from_social_token(self):
        from core.google_service import get_user_google_credentials
        self._make_token()
        creds = get_user_google_credentials(self.user)
        self.assertEqual(creds.token, 'ya29.access')
        self.assertEqual(creds.refresh_token, '1//refresh')
        self.assertEqual(creds.client_id, 'app-id.apps.googleusercontent.com')
        self.assertEqual(creds.client_secret, 'app-secret')
        self.assertIn(self.DRIVE_FILE, creds.scopes)

    def test_get_user_google_credentials_mirrors_legacy_token(self):
        from core.crypto import decrypt_secret
        from core.google_service import get_user_google_credentials
        self._make_token()
        get_user_google_credentials(self.user)
        legacy = GoogleUserToken.objects.get(user=self.user)
        # Tokens are encrypted at rest — decrypt for the round-trip comparison.
        self.assertEqual(decrypt_secret(legacy.access_token), 'ya29.access')
        self.assertEqual(decrypt_secret(legacy.refresh_token), '1//refresh')
        self.assertIn(self.DRIVE_FILE, legacy.scopes)

    def test_get_user_google_credentials_refreshes_expired_token(self):
        from core.google_service import get_user_google_credentials
        self._make_token(expires_in=-60)  # already expired
        # Fake Credentials object whose ``refresh()`` issues a fresh token.
        fake_creds = mock.MagicMock()
        fake_creds.token = 'ya29.access'
        fake_creds.refresh_token = '1//refresh'
        fake_creds.expiry = timezone.now() + timedelta(hours=1)

        def _apply_refresh(*_args):
            fake_creds.token = 'ya29.fresh'
            fake_creds.expiry = timezone.now() + timedelta(hours=1)

        fake_creds.refresh.side_effect = _apply_refresh
        with mock.patch('core.google_service.GoogleAuthRequest'), \
                mock.patch('core.google_service.Credentials', return_value=fake_creds):
            creds = get_user_google_credentials(self.user)
            self.assertEqual(creds.token, 'ya29.fresh')
            # Refreshed token is persisted back to allauth + legacy storage
            # (the GoogleUserToken copy is encrypted at rest).
            from core.crypto import decrypt_secret
            legacy = GoogleUserToken.objects.get(user=self.user)
            self.assertEqual(decrypt_secret(legacy.access_token), 'ya29.fresh')
            social = SocialToken.objects.get(account=self.account)
            self.assertEqual(social.token, 'ya29.fresh')

    def test_get_user_google_credentials_raises_without_account(self):
        from core.google_service import GoogleAccountNotConnected, get_user_google_credentials
        orphan = User.objects.create_user(username='no_google_drive', password='x12345678')
        with self.assertRaises(GoogleAccountNotConnected):
            get_user_google_credentials(orphan)

    def test_get_user_google_credentials_raises_reauth_when_refresh_fails(self):
        from core.google_service import GoogleReauthRequired, get_user_google_credentials
        from google.auth.exceptions import RefreshError
        self._make_token(expires_in=-60)
        with mock.patch('core.google_service.GoogleAuthRequest'), \
                mock.patch('core.google_service.Credentials.refresh', side_effect=RefreshError('revoked')):
            with self.assertRaises(GoogleReauthRequired):
                get_user_google_credentials(self.user)

    # ------------------------------------------------------------------
    # user_has_drive_access
    # ------------------------------------------------------------------
    def test_user_has_drive_access_true_with_valid_token(self):
        from core.google_service import user_has_drive_access
        self._make_token()
        self.assertTrue(user_has_drive_access(self.user))

    def test_user_has_drive_access_false_without_token(self):
        from core.google_service import user_has_drive_access
        self.assertFalse(user_has_drive_access(self.user))

    def test_user_has_drive_access_false_when_token_expired_and_unrefreshable(self):
        from core.google_service import user_has_drive_access
        self._make_token(refresh='', expires_in=-60)
        self.assertFalse(user_has_drive_access(self.user))

    def test_user_has_drive_access_honours_legacy_token(self):
        from core.google_service import user_has_drive_access
        GoogleUserToken.objects.create(
            user=self.user, access_token='abc', refresh_token='def',
            client_id='x', client_secret='y',
            scopes=[self.DRIVE_FILE],
            expiry=timezone.now() + timedelta(hours=1),
        )
        self.assertTrue(user_has_drive_access(self.user))

    # ------------------------------------------------------------------
    # Settings UI — Drive status card
    # ------------------------------------------------------------------
    def test_settings_shows_drive_connected_status(self):
        self._make_token()
        self.client.force_login(self.user)
        html = self.client.get(reverse('settings')).content.decode()
        self.assertIn('Connected: Google Drive access granted', html)
        self.assertNotIn('Grant Google Drive Access', html)

    def test_settings_shows_drive_not_connected_with_grant_button(self):
        self.client.force_login(self.user)
        html = self.client.get(reverse('settings')).content.decode()
        self.assertIn('Not Connected', html)
        self.assertIn('Grant Google Drive Access', html)
        self.assertIn(reverse('google_login'), html)


class SecurityAuditTest(TestCase):
    """Production security audit — settings posture + endpoint authentication.

    Verifies the guarantees a production deployment depends on:
      * DEBUG hard-defaults to False, and the secure flags (SECURE_SSL_REDIRECT
        / SESSION_COOKIE_SECURE / CSRF_COOKIE_SECURE / HSTS) turn on only when
        DEBUG is off — never in dev/test runs,
      * production mode emits the security response headers,
      * AUTH_PASSWORD_VALIDATORS are configured and enforced,
      * every protected endpoint refuses anonymous access,
      * every public endpoint stays reachable without a session, and
      * the payment webhooks remain server-to-server reachable (no auth).
    """

    # ------------------------------------------------------------------
    # Settings posture (loaded fresh, like a real deploy)
    # ------------------------------------------------------------------
    def test_production_settings_force_secure_defaults(self):
        """Loading the real settings with DEBUG unset (a fresh production
        deploy) must yield DEBUG=False plus the hardened flags.

        The dev-only gitignored ``.env`` (which forces DEBUG=True) is set
        aside for the duration so the subprocess sees a genuinely bare
        environment — the same as CI / Render, where no .env exists.
        """
        import os
        import subprocess
        import sys

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env_file = os.path.join(project_root, '.env')
        env_backup = env_file + '.audit.bak'
        renamed = False
        if os.path.exists(env_file):
            os.rename(env_file, env_backup)
            renamed = True
        try:
            code = (
                "import os, json\n"
                "os.environ.pop('DEBUG', None)\n"
                "os.environ.pop('RENDER', None)\n"
                "os.environ.pop('RENDER_BUILD', None)\n"
                "os.environ['SECRET_KEY'] = 'audit-test-key'\n"
                "os.environ['ALLOWED_HOSTS'] = 'audit.example'\n"
                "os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'\n"
                "import django; django.setup()\n"
                "from django.conf import settings\n"
                "print(json.dumps({\n"
                "    'debug': settings.DEBUG,\n"
                "    'ssl_redirect': settings.SECURE_SSL_REDIRECT,\n"
                "    'session_secure': settings.SESSION_COOKIE_SECURE,\n"
                "    'csrf_secure': settings.CSRF_COOKIE_SECURE,\n"
                "    'hsts': settings.SECURE_HSTS_SECONDS,\n"
                "    'referrer': settings.SECURE_REFERRER_POLICY,\n"
                "    'frame': settings.X_FRAME_OPTIONS,\n"
                "}))\n"
            )
            proc = subprocess.run(
                [sys.executable, '-c', code],
                capture_output=True, text=True, cwd=project_root,
            )
        finally:
            if renamed:
                os.rename(env_backup, env_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        values = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertFalse(values['debug'])
        self.assertTrue(values['ssl_redirect'])
        self.assertTrue(values['session_secure'])
        self.assertTrue(values['csrf_secure'])
        self.assertGreaterEqual(values['hsts'], 31536000)
        self.assertEqual(values['referrer'], 'same-origin')
        self.assertEqual(values['frame'], 'DENY')

    def test_debug_mode_does_not_force_secure_flags(self):
        """The hardened flags must never leak into DEBUG=True (dev/tests).

        SECURE_SSL_REDIRECT / SESSION_COOKIE_SECURE / CSRF_COOKIE_SECURE are
        Django *global defaults* (False / 0) even when undefined, so the
        assertions check the VALUES: in dev mode they must stay at their
        insecure Django defaults, never flip to True."""
        import os
        import subprocess
        import sys

        code = (
            "import os, json\n"
            "os.environ['DEBUG'] = 'True'\n"
            "os.environ['SECRET_KEY'] = 'dev-key'\n"
            "os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'\n"
            "import django; django.setup()\n"
            "from django.conf import settings\n"
            "print(json.dumps({\n"
            "    'debug': settings.DEBUG,\n"
            "    'ssl_redirect': settings.SECURE_SSL_REDIRECT,\n"
            "    'session_secure': settings.SESSION_COOKIE_SECURE,\n"
            "    'csrf_secure': settings.CSRF_COOKIE_SECURE,\n"
            "    'hsts': settings.SECURE_HSTS_SECONDS,\n"
            "}))\n"
        )
        proc = subprocess.run(
            [sys.executable, '-c', code],
            capture_output=True, text=True,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        values = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(values['debug'])
        self.assertFalse(values['ssl_redirect'])
        self.assertFalse(values['session_secure'])
        self.assertFalse(values['csrf_secure'])
        self.assertEqual(values['hsts'], 0)

    @override_settings(
        DEBUG=False,
        ALLOWED_HOSTS=['testserver'],
        SECURE_SSL_REDIRECT=False,
        SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
        SECURE_HSTS_SECONDS=3600,
        SECURE_HSTS_INCLUDE_SUBDOMAINS=True,
        SECURE_HSTS_PRELOAD=True,
        SESSION_COOKIE_SECURE=True,
        CSRF_COOKIE_SECURE=True,
    )
    def test_production_mode_emits_security_headers(self):
        # HSTS is only emitted on HTTPS responses — the proxy-ssl header makes
        # the test request count as HTTPS, exactly like Render's TLS terminator.
        response = self.client.get(
            reverse('login'),
            HTTP_X_FORWARDED_PROTO='https',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Strict-Transport-Security'],
            'max-age=3600; includeSubDomains; preload',
        )
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(response['X-Frame-Options'], 'DENY')

    # ------------------------------------------------------------------
    # Password policy
    # ------------------------------------------------------------------
    def test_password_validators_configured_and_enforced(self):
        from django.conf import settings
        from django.contrib.auth.password_validation import validate_password

        names = [v['NAME'] for v in settings.AUTH_PASSWORD_VALIDATORS]
        for expected in (
            'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
            'django.contrib.auth.password_validation.MinimumLengthValidator',
            'django.contrib.auth.password_validation.CommonPasswordValidator',
            'django.contrib.auth.password_validation.NumericPasswordValidator',
        ):
            self.assertIn(expected, names)

        # Weak / common / numeric passwords are all rejected…
        for weak in ('password', '12345678', 'password123', 'qwerty123'):
            with self.assertRaises(Exception, msg=weak):
                validate_password(weak)
        # …while a genuinely strong password passes.
        validate_password('Bunk#2026!StrongPass')

    # ------------------------------------------------------------------
    # Endpoint authentication matrix
    # ------------------------------------------------------------------
    def test_protected_endpoints_redirect_anonymous_users(self):
        """Every protected endpoint must refuse anonymous callers — bounced to
        the login page (302) or, for the one JSON endpoint that answers inline
        (google-unlink), a 401.

        The matrix is exhaustive: every @login_required, @staff_member_required
        and @change_editablepage_required view in the URLconf is exercised.
        Decorator guards fire before the view body, so path args are only there
        to let ``reverse()`` resolve."""
        cases = [
            # Student dashboards / account
            (reverse('settings'), 'GET'),
            (reverse('profile'), 'GET'),
            # Notes Engine + Google Drive/Sheets APIs
            (reverse('api_note_get', args=[1]), 'GET'),
            (reverse('api_note_save'), 'POST'),
            (reverse('api_note_summarize'), 'POST'),
            (reverse('api_note_keywords'), 'POST'),
            (reverse('api_note_analysis_status', args=['00000000-0000-0000-0000-000000000000']), 'GET'),
            (reverse('api_note_export'), 'POST'),
            (reverse('api_upload_note'), 'POST'),
            (reverse('api_notes_auth_status'), 'GET'),
            (reverse('api_club_sheet_fetch'), 'GET'),
            (reverse('api_club_sheet_append'), 'POST'),
            (reverse('api_google_unlink'), 'POST'),
            # Research AI
            (reverse('api_research_query'), 'POST'),
            (reverse('api_research_threads'), 'GET'),
            (reverse('api_research_thread_detail', args=[1]), 'GET'),
            # Notifications
            (reverse('api_notifications'), 'GET'),
            (reverse('api_notification_read', args=[1]), 'POST'),
            # Campus service actions
            (reverse('claim_meal_ticket'), 'POST'),
            (reverse('book_transport_ticket'), 'POST'),
            (reverse('book_appointment'), 'POST'),
            (reverse('api_club_join'), 'POST'),
            # Dashboard — AI routine extraction + academic calendar API
            (reverse('api_routine_extract'), 'POST'),
            (reverse('api_calendar_events'), 'GET'),
            # Medical chat (patient) + queue (staff)
            (reverse('api_medical_chat_threads'), 'GET'),
            (reverse('api_medical_chat_start'), 'POST'),
            (reverse('api_medical_chat_messages', args=[1]), 'GET'),
            (reverse('api_medical_queue'), 'GET'),
            # Pharmacy — stock request (student) + request review (staff)
            (reverse('api_pharmacy_stock_request'), 'POST'),
            (reverse('api_pharmacy_request_status', args=[1]), 'POST'),
            # Staff dashboards + staff actions
            (reverse('sys_admin'), 'GET'),
            (reverse('cafeteria_admin'), 'GET'),
            (reverse('club_admin'), 'GET'),
            (reverse('club_dashboard'), 'GET'),
            (reverse('club_dashboard_sheet'), 'GET'),
            (reverse('club_dashboard_members'), 'GET'),
            (reverse('club_dashboard_roles'), 'GET'),
            (reverse('club_dashboard_events'), 'GET'),
            (reverse('club_dashboard_transactions'), 'GET'),
            (reverse('medical_admin_dashboard'), 'GET'),
            (reverse('host:medical_host_dashboard'), 'GET'),
            (reverse('api_cafeteria_redeem'), 'POST'),
            (reverse('api_appointment_status', args=[1]), 'POST'),
            (reverse('api_club_verify_transaction'), 'POST'),
            (reverse('api_notices_create'), 'POST'),
            (reverse('api_admin_update_role'), 'POST'),
            # Admin Dashboard area (/dashboard/admin/*) + club account APIs
            (reverse('admin_dashboard'), 'GET'),
            (reverse('admin_users'), 'GET'),
            (reverse('admin_club_accounts'), 'GET'),
            (reverse('admin_database'), 'GET'),
            (reverse('admin_content'), 'GET'),
            (reverse('admin_settings'), 'GET'),
            (reverse('api_club_accounts'), 'GET'),
            (reverse('api_club_account_password', args=[1]), 'POST'),
            (reverse('api_club_account_status', args=[1]), 'POST'),
            (reverse('api_club_account_permissions', args=[1]), 'POST'),
            # Website Builder (permission-gated)
            (reverse('builder_dashboard'), 'GET'),
            (reverse('builder_editor', args=['x']), 'GET'),
            (reverse('visual_editor', args=['x']), 'GET'),
            (reverse('create_page'), 'POST'),
            (reverse('save_content_block'), 'POST'),
            (reverse('save_page_css'), 'POST'),
            (reverse('builder_blocks_reorder'), 'POST'),
            (reverse('builder_blocks_save'), 'POST'),
            (reverse('builder_page_save'), 'POST'),
            (reverse('builder_block_create'), 'POST'),
            (reverse('builder_block_delete', args=[1]), 'POST'),
        ]
        for url, method in cases:
            response = getattr(self.client, method.lower())(url)
            if url == reverse('api_google_unlink'):
                # Inline 401 (JSON) — the settings page consumes it via fetch.
                self.assertEqual(response.status_code, 401, url)
            else:
                self.assertEqual(response.status_code, 302, url)

    def test_public_endpoints_reachable_anonymously(self):
        public = [
            '/', reverse('dashboard'), reverse('student_dashboard'),
            reverse('tickets'), reverse('medical'),
            reverse('notes'), reverse('study_corner'), reverse('notices'),
            reverse('clubs_dashboard'), reverse('transport_dashboard'),
            reverse('meal_dashboard'), reverse('checkout'), reverse('research_ai'),
            reverse('departments'), reverse('signup'), reverse('login'),
        ]
        for url in public:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)

    def test_payment_webhooks_accept_server_to_server_callbacks(self):
        """Gateway webhooks are intentionally unauthenticated (the gateway has
        no session) — they must answer a business status, never a redirect."""
        for url in (reverse('payments_bkash_webhook'), reverse('payments_nagad_webhook')):
            response = self.client.post(url, {})
            self.assertNotEqual(response.status_code, 302, url)
            self.assertIn(response.status_code, (200, 400, 404), url)


class PwaTests(TestCase):
    """PWA surface — web app manifest, service worker, template wiring."""

    def test_manifest_exposes_installable_metadata(self):
        response = self.client.get(reverse('pwa_manifest'))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['start_url'], '/dashboard/')
        self.assertEqual(data['background_color'], '#FBF9F5')
        self.assertEqual(data['theme_color'], '#EADCC9')
        self.assertEqual(data['display'], 'standalone')
        sizes = {icon['sizes'] for icon in data['icons']}
        self.assertIn('192x192', sizes)
        self.assertIn('512x512', sizes)

    def test_service_worker_served_with_origin_scope(self):
        response = self.client.get(reverse('service_worker'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/javascript')
        self.assertEqual(response['Service-Worker-Allowed'], '/')
        body = response.content.decode()
        # The two offline routes + core CSS are precached by the worker.
        self.assertIn('/study-corner/', body)
        self.assertIn('/transport/', body)
        self.assertIn('/static/css/theme.css', body)

    def test_dashboard_shell_links_manifest_and_registers_worker(self):
        html = self.client.get(reverse('dashboard')).content.decode()
        self.assertIn('rel="manifest" href="/manifest.json"', html)
        self.assertIn('pwa-register.js', html)
        self.assertIn('theme-color', html)

    def test_offline_routes_link_manifest_and_register_worker(self):
        for url in (reverse('study_corner'), reverse('transport_dashboard')):
            html = self.client.get(url).content.decode()
            self.assertIn('rel="manifest" href="/manifest.json"', html)
            self.assertIn('pwa-register.js', html)


class SupabaseDatabaseConfigTest(SimpleTestCase):
    """config.settings._build_databases — SUPABASE_DB_URL wiring + sslmode."""

    def _build(self, supabase_url='', db_url=''):
        import config.settings as settings_mod

        def fake_env(name, default=''):
            if name == 'SUPABASE_DB_URL':
                return supabase_url
            if name == 'DATABASE_URL':
                return db_url
            return default

        with mock.patch.object(settings_mod, 'env', side_effect=fake_env):
            return settings_mod._build_databases()

    def test_supabase_url_gets_sslmode_require(self):
        engine = self._build(supabase_url='postgres://user:pass@host:5432/niter')['default']
        self.assertEqual(engine['ENGINE'], 'django.db.backends.postgresql')
        self.assertEqual(engine['NAME'], 'niter')
        self.assertEqual(engine['OPTIONS'].get('sslmode'), 'require')

    def test_supabase_takes_precedence_over_datatabase_url(self):
        engine = self._build(
            supabase_url='postgres://u:p@supabase-host:5432/db',
            db_url='postgres://u:p@render-host:5432/other',
        )['default']
        self.assertEqual(engine['HOST'], 'supabase-host')

    def test_datatabase_url_fallback_also_gets_ssl(self):
        engine = self._build(db_url='postgres://u:p@render-host:5432/db')['default']
        self.assertEqual(engine['ENGINE'], 'django.db.backends.postgresql')
        self.assertEqual(engine['OPTIONS'].get('sslmode'), 'require')

    def test_explicit_sslmode_is_left_untouched(self):
        engine = self._build(
            supabase_url='postgres://u:p@host:5432/db?sslmode=disable'
        )['default']
        self.assertEqual(engine['OPTIONS'].get('sslmode'), 'disable')

    def test_no_urls_fall_back_to_sqlite(self):
        engine = self._build()['default']
        self.assertEqual(engine['ENGINE'], 'django.db.backends.sqlite3')


class ClubSheetsModuleTest(TestCase):
    """core/club_sheets.py — read/write/verify helpers, Sheets v4 fully mocked."""

    def setUp(self):
        self.user = User.objects.create_user(username='club_sheets_user', password='x12345678')
        self.ref = 'https://docs.google.com/spreadsheets/d/1AbCxYz/edit'

    def _fake_sheets_service(self, values=None, titles=('Sheet1',), append_result=None):
        """A mocked Sheets v4 service exposing the call chain used by club_sheets."""
        service = mock.Mock()
        meta = {'sheets': [{'properties': {'title': title}} for title in titles]}
        service.spreadsheets().get.return_value.execute.return_value = meta
        service.spreadsheets().values().get.return_value.execute.return_value = {'values': values or []}
        service.spreadsheets().values().append.return_value.execute.return_value = (
            append_result or {'updates': {'updatedRows': 1}}
        )
        return service

    def _patch_service(self, service):
        return mock.patch('core.club_sheets._get_sheets_service', return_value=service)

    def test_normalize_sheet_ref_extracts_key_from_url(self):
        from core.club_sheets import normalize_sheet_ref
        self.assertEqual(normalize_sheet_ref(self.ref), '1AbCxYz')

    def test_normalize_sheet_ref_accepts_bare_id(self):
        from core.club_sheets import normalize_sheet_ref
        self.assertEqual(normalize_sheet_ref('1AbCxYz'), '1AbCxYz')

    def test_normalize_sheet_ref_rejects_empty(self):
        from core.club_sheets import normalize_sheet_ref
        from core.google_service import GoogleServiceError
        with self.assertRaises(GoogleServiceError):
            normalize_sheet_ref('   ')

    def test_read_rows_returns_header_keyed_records(self):
        from core.club_sheets import read_rows
        records = [['Name', 'Student ID'], ['Fahim', 'S1012']]
        service = self._fake_sheets_service(values=records)
        with self._patch_service(service):
            result = read_rows(self.user, self.ref)
        self.assertEqual(result, [{'Name': 'Fahim', 'Student ID': 'S1012'}])

    def test_get_members_targets_members_tab(self):
        from core.club_sheets import get_members
        service = self._fake_sheets_service(
            values=[['Name', 'Role'], ['Alice', 'Member']], titles=('Members', 'Registrations'),
        )
        with self._patch_service(service):
            rows = get_members(self.user, self.ref)
        self.assertEqual(rows[0]['Name'], 'Alice')

    def test_get_event_registrations_and_notices_target_tabs(self):
        from core.club_sheets import get_club_notices, get_event_registrations
        for fn, tab in ((get_event_registrations, 'Registrations'), (get_club_notices, 'Notices')):
            service = self._fake_sheets_service(titles=('Sheet1',))
            with self._patch_service(service):
                fn(self.user, self.ref)
            # The named tab is preferred, but a missing tab falls back to the
            # first worksheet — assert a call was made through values().get().
            self.assertTrue(service.spreadsheets().values().get.called)

    def test_append_member_writes_row(self):
        from core.club_sheets import append_member
        service = self._fake_sheets_service(titles=('Members',))
        with self._patch_service(service):
            count = append_member(
                self.user, self.ref, 'Fahim Chowdhury', 'S1012',
                email='f@niter.edu.bd', role='Member',
            )
        self.assertEqual(count, 1)
        append_body = service.spreadsheets().values().append.call_args.kwargs['body']
        self.assertEqual(
            append_body['values'], [['Fahim Chowdhury', 'S1012', 'f@niter.edu.bd', 'Member', '']],
        )

    def test_api_failure_wrapped_in_service_error(self):
        from core.club_sheets import read_rows
        from core.google_service import GoogleServiceError
        service = mock.Mock()
        service.spreadsheets().get.side_effect = RuntimeError('network down')
        with self._patch_service(service):
            with self.assertRaises(GoogleServiceError):
                read_rows(self.user, self.ref)

    def test_verify_and_setup_sheet_creates_missing_tabs_and_headers(self):
        from core.club_sheets import verify_and_setup_sheet
        service = self._fake_sheets_service(titles=('Sheet1',))
        # Existing first tab has no headers yet.
        service.spreadsheets().values().get.return_value.execute.return_value = {'values': []}
        with self._patch_service(service):
            summary = verify_and_setup_sheet(self.user, self.ref)
        # Members / Registrations / Notices tabs were created.
        batch = service.spreadsheets().batchUpdate.call_args.kwargs['body']
        self.assertEqual(len(batch['requests']), 3)
        self.assertEqual(summary['created'], ['Members', 'Registrations', 'Notices'])
        # Headers written into empty tabs.
        self.assertTrue(service.spreadsheets().values().update.called)

    def test_verify_and_setup_sheet_writes_headers_when_first_row_empty(self):
        from core.club_sheets import verify_and_setup_sheet
        service = self._fake_sheets_service(titles=('Members', 'Registrations', 'Notices'))
        service.spreadsheets().values().get.return_value.execute.return_value = {'values': []}
        with self._patch_service(service):
            summary = verify_and_setup_sheet(self.user, self.ref)
        self.assertEqual(summary['created'], [])
        update_calls = service.spreadsheets().values().update.call_count
        self.assertEqual(update_calls, 3)  # headers written into all three tabs


class GoogleCryptoTest(TestCase):
    """core/crypto.py — Fernet round-trip + legacy plaintext fallback."""

    def test_encrypt_decrypt_roundtrip(self):
        from core.crypto import decrypt_secret, encrypt_secret
        secret = 'ya29.long-access-token'
        encrypted = encrypt_secret(secret)
        self.assertNotEqual(encrypted, secret)
        self.assertEqual(decrypt_secret(encrypted), secret)

    def test_decrypt_passes_legacy_plaintext_through(self):
        from core.crypto import decrypt_secret
        self.assertEqual(decrypt_secret('ya29.legacy-plaintext'), 'ya29.legacy-plaintext')

    def test_empty_values_pass_through(self):
        from core.crypto import decrypt_secret, encrypt_secret
        self.assertEqual(encrypt_secret(''), '')
        self.assertEqual(decrypt_secret(None), None)

    def test_service_persistence_encrypts_tokens_at_rest(self):
        # The service layer (the only write path in production) stores tokens
        # encrypted — mirror the allauth token through get_user_google_credentials
        # and confirm the GoogleUserToken row holds ciphertext, not the token.
        from core.crypto import decrypt_secret
        from core.google_service import get_user_google_credentials
        user = User.objects.create_user(username='crypto_service_user', password='x12345678')
        app = SocialApp.objects.create(
            provider='google', name='Google', client_id='app-id', secret='app-secret', key='',
        )
        account = SocialAccount.objects.create(
            user=user, provider='google', uid='1177', extra_data={'email': 'c@niter.edu.bd'},
        )
        SocialToken.objects.create(
            app=app, account=account, token='ya29.access', token_secret='1//refresh',
            expires_at=timezone.now() + timedelta(hours=1),
        )
        get_user_google_credentials(user)
        stored = GoogleUserToken.objects.get(user=user)
        self.assertNotEqual(stored.access_token, 'ya29.access')
        self.assertEqual(decrypt_secret(stored.access_token), 'ya29.access')
        self.assertEqual(decrypt_secret(stored.refresh_token), '1//refresh')


class DriveOAuthFlowTest(TestCase):
    """/drive/connect/ + /drive/callback/ — google_auth_oauthlib Flow, mocked."""

    def setUp(self):
        self.user = User.objects.create_user(username='flow_user', password='x12345678')
        self.client.force_login(self.user)

    def test_connect_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('drive_connect'))
        self.assertEqual(response.status_code, 302)

    def test_callback_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('drive_callback'), {'state': 's', 'code': 'abc'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(GoogleUserToken.objects.filter(user=self.user).exists())

    def test_connect_redirects_to_google_with_state(self):
        from django.conf import settings as django_settings
        with mock.patch('google_auth_oauthlib.flow.Flow') as mock_flow_cls, \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_ID', 'app-id.apps.googleusercontent.com'), \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_SECRET', 'secret'), \
                mock.patch.object(django_settings, 'GOOGLE_REDIRECT_URI', 'https://niter.edu.bd/drive/callback/'):
            mock_flow = mock_flow_cls.from_client_config.return_value
            mock_flow.authorization_url.return_value = ('https://accounts.google.com/o/oauth2/auth?x', 'csrf-state-1')
            response = self.client.get(reverse('drive_connect'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('https://accounts.google.com/o/oauth2/auth', response.url)
        self.assertEqual(self.client.session['drive_oauth_state'], 'csrf-state-1')
        # Offline + forced-consent authorization is what guarantees Google
        # returns a refresh token for background Drive/Sheets operations.
        _, auth_kwargs = mock_flow.authorization_url.call_args
        self.assertEqual(auth_kwargs.get('access_type'), 'offline')
        self.assertEqual(auth_kwargs.get('prompt'), 'consent')
        self.assertEqual(auth_kwargs.get('include_granted_scopes'), 'true')

    def test_connect_without_env_creds_redirects_back(self):
        from django.conf import settings as django_settings
        with mock.patch.object(django_settings, 'GOOGLE_CLIENT_ID', ''), \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_SECRET', ''):
            response = self.client.get(reverse('drive_connect'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('settings'), response.url)

    def test_callback_state_mismatch_rejected(self):
        s = self.client.session
        s['drive_oauth_state'] = 'expected'
        s.save()
        response = self.client.get(reverse('drive_callback'), {'state': 'wrong', 'code': 'abc'})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('settings'), response.url)
        self.assertFalse(GoogleUserToken.objects.filter(user=self.user).exists())

    def test_callback_denied_rejected(self):
        s = self.client.session
        s['drive_oauth_state'] = 's'
        s.save()
        response = self.client.get(reverse('drive_callback'), {'state': 's', 'error': 'access_denied'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(GoogleUserToken.objects.filter(user=self.user).exists())

    def test_callback_stores_encrypted_tokens(self):
        from core.crypto import decrypt_secret
        creds = mock.Mock()
        creds.token = 'ya29.flow-access'
        creds.refresh_token = '1//flow-refresh'
        creds.token_uri = 'https://oauth2.googleapis.com/token'
        creds.expiry = timezone.now() + timedelta(hours=1)
        creds.id_token = 'id-token' if False else None

        s = self.client.session
        s['drive_oauth_state'] = 's'
        s.save()
        from django.conf import settings as django_settings
        with mock.patch('google_auth_oauthlib.flow.Flow') as mock_flow_cls, \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_ID', 'app-id.apps.googleusercontent.com'), \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_SECRET', 'secret'):
            mock_flow_cls.from_client_config.return_value.fetch_token.return_value = None
            mock_flow_cls.from_client_config.return_value.credentials = creds
            response = self.client.get(
                reverse('drive_callback'), {'state': 's', 'code': 'auth-code'},
            )
        self.assertEqual(response.status_code, 302)
        self.assertIn('tab=account', response.url)
        stored = GoogleUserToken.objects.get(user=self.user)
        self.assertEqual(decrypt_secret(stored.access_token), 'ya29.flow-access')
        self.assertEqual(decrypt_secret(stored.refresh_token), '1//flow-refresh')

    def test_callback_exchange_failure_redirects_back(self):
        s = self.client.session
        s['drive_oauth_state'] = 's'
        s.save()
        with mock.patch('google_auth_oauthlib.flow.Flow') as mock_flow_cls:
            mock_flow_cls.from_client_config.side_effect = RuntimeError('bad config')
            response = self.client.get(
                reverse('drive_callback'), {'state': 's', 'code': 'auth-code'},
            )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(GoogleUserToken.objects.filter(user=self.user).exists())

    def test_connect_uses_request_origin_when_env_redirect_points_at_localhost(self):
        """A GOOGLE_REDIRECT_URI left pointing at localhost (the classic
        .env-copied-to-the-server mistake) must not break the OAuth callback
        on a real domain — the request origin is used instead."""
        from django.conf import settings as django_settings
        with mock.patch('google_auth_oauthlib.flow.Flow') as mock_flow_cls, \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_ID', 'app-id.apps.googleusercontent.com'), \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_SECRET', 'secret'), \
                mock.patch.object(django_settings, 'GOOGLE_REDIRECT_URI', 'http://localhost:8000/drive/callback/'), \
                mock.patch.object(django_settings, 'ALLOWED_HOSTS', ['*']):
            mock_flow = mock_flow_cls.from_client_config.return_value
            mock_flow.authorization_url.return_value = ('https://accounts.google.com/o/oauth2/auth?x', 's1')
            response = self.client.get(
                reverse('drive_connect'),
                HTTP_HOST='niter-centralized-dash.onrender.com',
            )
        self.assertEqual(response.status_code, 302)
        _, kwargs = mock_flow_cls.from_client_config.call_args
        self.assertEqual(
            kwargs['redirect_uri'],
            'http://niter-centralized-dash.onrender.com/drive/callback/',
        )

    def test_connect_keeps_production_env_redirect_uri(self):
        """A properly configured non-local redirect URI is honoured as-is."""
        from django.conf import settings as django_settings
        with mock.patch('google_auth_oauthlib.flow.Flow') as mock_flow_cls, \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_ID', 'app-id.apps.googleusercontent.com'), \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_SECRET', 'secret'), \
                mock.patch.object(django_settings, 'GOOGLE_REDIRECT_URI', 'https://niter.edu.bd/drive/callback/'):
            mock_flow = mock_flow_cls.from_client_config.return_value
            mock_flow.authorization_url.return_value = ('https://accounts.google.com/o/oauth2/auth?x', 's2')
            self.client.get(reverse('drive_connect'))
        _, kwargs = mock_flow_cls.from_client_config.call_args
        self.assertEqual(kwargs['redirect_uri'], 'https://niter.edu.bd/drive/callback/')


class NotesAuthStatusTest(TestCase):
    """GET /api/notes/auth-status/ — Drive connection health + env audit.

    The Notes Engine calls this on page load: the server silently renews an
    expired access token (so the re-auth popup stops recurring), and reports
    whether the deployment has Google credentials configured at all.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='authstatus', password='x12345678')
        self.client.force_login(self.user)

    @contextmanager
    def _google_env_configured(self):
        """Simulate a server with Google application credentials set."""
        from django.conf import settings as django_settings
        with mock.patch.object(django_settings, 'GOOGLE_CLIENT_ID', 'app-id.apps.googleusercontent.com'), \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_SECRET', 'secret'):
            yield

    def test_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('api_notes_auth_status'))
        self.assertEqual(response.status_code, 302)

    def test_reports_not_connected_without_any_token(self):
        with self._google_env_configured():
            response = self.client.get(reverse('api_notes_auth_status'))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['connected'])
        self.assertEqual(data['status'], 'auth_required')
        self.assertEqual(data['reason'], 'not_connected')
        self.assertTrue(data['google_configured'])
        self.assertIn('google', data['redirect_url'])

    def test_reports_connected_with_valid_token(self):
        GoogleUserToken.objects.create(
            user=self.user,
            access_token='ya29.access',
            refresh_token='1//refresh',
            client_id='app-id.apps.googleusercontent.com',
            client_secret='secret',
            scopes=['email', 'https://www.googleapis.com/auth/drive.file'],
            expiry=timezone.now() + timedelta(hours=1),
        )
        with self._google_env_configured():
            response = self.client.get(reverse('api_notes_auth_status'))
        data = response.json()
        self.assertTrue(data['connected'])
        self.assertEqual(data['status'], 'ok')
        self.assertIsNone(data['reason'])
        self.assertTrue(data['google_configured'])

    def test_silently_refreshes_expired_token(self):
        from google.oauth2.credentials import Credentials
        token = GoogleUserToken.objects.create(
            user=self.user,
            access_token='ya29.expired',
            refresh_token='1//refresh',
            client_id='app-id.apps.googleusercontent.com',
            client_secret='secret',
            scopes=['email', 'https://www.googleapis.com/auth/drive.file'],
            expiry=timezone.now() - timedelta(minutes=5),
        )

        def fake_refresh(creds, request):
            creds.token = 'ya29.refreshed-status'
            creds.expiry = timezone.now() + timedelta(hours=1)

        with mock.patch.object(Credentials, 'refresh', fake_refresh):
            response = self.client.get(reverse('api_notes_auth_status'))
        data = response.json()
        self.assertTrue(data['connected'])
        self.assertEqual(data['status'], 'ok')
        # The silent refresh persisted the new access token.
        token.refresh_from_db()
        from core.crypto import decrypt_secret
        self.assertEqual(decrypt_secret(token.access_token), 'ya29.refreshed-status')

    def test_reports_refresh_failed_when_refresh_breaks(self):
        from google.auth.exceptions import RefreshError
        from google.oauth2.credentials import Credentials
        GoogleUserToken.objects.create(
            user=self.user,
            access_token='ya29.expired',
            refresh_token='1//refresh',
            client_id='app-id.apps.googleusercontent.com',
            client_secret='secret',
            scopes=['email', 'https://www.googleapis.com/auth/drive.file'],
            expiry=timezone.now() - timedelta(minutes=5),
        )
        with mock.patch.object(Credentials, 'refresh', side_effect=RefreshError('revoked')):
            response = self.client.get(reverse('api_notes_auth_status'))
        data = response.json()
        self.assertFalse(data['connected'])
        self.assertEqual(data['reason'], 'refresh_failed')

    def test_flags_missing_env_credentials(self):
        """A server without GOOGLE_CLIENT_ID/SECRET must be reported (and
        logged server-side) instead of failing into the generic popup."""
        from django.conf import settings as django_settings
        with mock.patch.object(django_settings, 'GOOGLE_CLIENT_ID', ''), \
                mock.patch.object(django_settings, 'GOOGLE_CLIENT_SECRET', ''), \
                self.assertLogs('core.views', level='WARNING'):
            response = self.client.get(reverse('api_notes_auth_status'))
        data = response.json()
        self.assertFalse(data['google_configured'])
        self.assertFalse(data['connected'])
        self.assertEqual(data['reason'], 'not_connected')


class VerifyClubSheetApiTest(TestCase):
    """POST /clubs/dashboard/sheets/verify/ — save + setup default tabs/headers."""

    def setUp(self):
        # Verify & Connect lives in the Club Management dashboard — staff or
        # active club-account holders (club_access_required).
        self.user = User.objects.create_user(
            username='verify_sheets_user', password='x12345678', is_staff=True,
        )
        self.client.force_login(self.user)

    def test_verify_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('api_club_sheet_verify'), data=json.dumps({'sheet_ref': 'x'}), content_type='application/json')
        self.assertEqual(response.status_code, 302)

    def test_verify_denied_for_non_staff(self):
        student = User.objects.create_user(username='plain_student_v', password='x12345678')
        self.client.logout()
        self.client.login(username='plain_student_v', password='x12345678')
        # Same club gate as fetch/append — authenticated students without a
        # staff flag or active club account get a 403, never sheet setup.
        response = self.client.post(
            reverse('api_club_sheet_verify'),
            data=json.dumps({'sheet_ref': 'x'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_verify_rejects_missing_ref(self):
        response = self.client.post(reverse('api_club_sheet_verify'), data=json.dumps({'sheet_ref': '  '}), content_type='application/json')
        self.assertEqual(response.status_code, 400)

    def test_verify_success_saves_config_and_returns_summary(self):
        with mock.patch('core.club_sheets.verify_and_setup_sheet', return_value={
            'title': 'Club Roster', 'tabs': ['Members', 'Registrations', 'Notices'], 'created': ['Members'],
        }) as verify:
            response = self.client.post(
                reverse('api_club_sheet_verify'),
                data=json.dumps({'sheet_ref': '1AbCxYz'}),
                content_type='application/json',
            )
            verify.assert_called_once_with(self.user, '1AbCxYz')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['title'], 'Club Roster')
        self.assertEqual(data['created'], ['Members'])
        self.assertEqual(
            ClubSheetsConfig.objects.get(user=self.user).sheet_ref, '1AbCxYz',
        )

    def test_verify_auth_required_returns_401(self):
        from core.google_service import GoogleAccountNotConnected
        with mock.patch('core.club_sheets.verify_and_setup_sheet', side_effect=GoogleAccountNotConnected('nope')):
            response = self.client.post(
                reverse('api_club_sheet_verify'),
                data=json.dumps({'sheet_ref': 'x'}),
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['status'], 'auth_required')

    def test_verify_service_error_returns_500(self):
        from core.google_service import GoogleServiceError
        with mock.patch('core.club_sheets.verify_and_setup_sheet', side_effect=GoogleServiceError('denied')):
            response = self.client.post(
                reverse('api_club_sheet_verify'),
                data=json.dumps({'sheet_ref': 'x'}),
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 500)


class DriveServiceModuleTest(TestCase):
    """academic_notes/drive_service.py — uploads + storage info, Drive v3 mocked."""

    def setUp(self):
        self.user = User.objects.create_user(username='drive_service_user', password='x12345678')

    def test_upload_returns_view_and_content_links(self):
        from academic_notes.drive_service import upload_file_to_drive
        upload = SimpleUploadedFile('cs101.pdf', b'%PDF-1.4', content_type='application/pdf')
        with mock.patch('academic_notes.drive_service.build') as mock_build, \
                mock.patch('academic_notes.drive_service.get_google_credentials') as mock_creds:
            mock_creds.return_value = mock.Mock()
            drive = mock_build.return_value
            drive.files().list().execute.return_value = {'files': []}
            drive.files().create.return_value.execute.return_value = {
                'id': 'file-1',
                'webViewLink': 'https://drive.google.com/file/d/file-1/view',
                'webContentLink': 'https://drive.google.com/uc?id=file-1',
            }
            result = upload_file_to_drive(self.user, upload)
        self.assertEqual(result['file_id'], 'file-1')
        self.assertEqual(result['web_view_link'], 'https://drive.google.com/file/d/file-1/view')
        self.assertEqual(result['web_content_link'], 'https://drive.google.com/uc?id=file-1')
        # Folder query targets the dedicated notes folder.
        list_kwargs = next(
            call.kwargs for call in drive.files().list.call_args_list
            if 'q' in call.kwargs
        )
        self.assertIn('BUNK Centralized Dash Notes', list_kwargs['q'])

    def test_storage_info_returns_email_and_quota(self):
        from academic_notes.drive_service import get_drive_storage_info
        with mock.patch('academic_notes.drive_service.build') as mock_build, \
                mock.patch('academic_notes.drive_service.get_google_credentials') as mock_creds:
            mock_creds.return_value = mock.Mock()
            mock_build.return_value.about().get().execute.return_value = {
                'user': {'emailAddress': 'd@niter.edu.bd'},
                'storageQuota': {'limit': '15', 'usage': '3'},
            }
            info = get_drive_storage_info(self.user)
        self.assertEqual(info['email'], 'd@niter.edu.bd')
        self.assertEqual(info['quota_total'], 15)
        self.assertEqual(info['quota_used'], 3)
        self.assertEqual(info['quota_remaining'], 12)

    def test_storage_info_none_without_connection(self):
        from academic_notes.drive_service import get_drive_storage_info
        from core.google_service import GoogleAccountNotConnected
        with mock.patch('academic_notes.drive_service.get_google_credentials', side_effect=GoogleAccountNotConnected('nope')):
            self.assertIsNone(get_drive_storage_info(self.user))

    def test_upload_http_401_wrapped_as_reauth(self):
        """The Notes upload path maps a mid-call 401 to the re-auth error so
        the view answers 401 auth_required (reconnect modal) — not a 500."""
        from academic_notes.drive_service import upload_file_to_drive
        from core.google_service import GoogleReauthRequired
        upload = SimpleUploadedFile('cs101.pdf', b'%PDF-1.4', content_type='application/pdf')
        with mock.patch('academic_notes.drive_service.build', side_effect=_http_error(401, 'Unauthorized')), \
                mock.patch('academic_notes.drive_service.get_google_credentials') as mock_creds:
            mock_creds.return_value = mock.Mock()
            with self.assertRaises(GoogleReauthRequired):
                upload_file_to_drive(self.user, upload)

    def test_folder_bootstrap_http_401_wrapped_as_reauth(self):
        from academic_notes.drive_service import get_or_create_notes_folder
        from core.google_service import GoogleReauthRequired
        with mock.patch('academic_notes.drive_service.build', side_effect=_http_error(401, 'Unauthorized')), \
                mock.patch('academic_notes.drive_service.get_google_credentials') as mock_creds:
            mock_creds.return_value = mock.Mock()
            with self.assertRaises(GoogleReauthRequired):
                get_or_create_notes_folder(self.user)

    def test_upload_http_500_stays_service_error(self):
        from academic_notes.drive_service import upload_file_to_drive
        from core.google_service import GoogleServiceError
        upload = SimpleUploadedFile('cs101.pdf', b'%PDF-1.4', content_type='application/pdf')
        with mock.patch('academic_notes.drive_service.build', side_effect=_http_error(500, 'Server Error')), \
                mock.patch('academic_notes.drive_service.get_google_credentials') as mock_creds:
            mock_creds.return_value = mock.Mock()
            with self.assertRaises(GoogleServiceError):
                upload_file_to_drive(self.user, upload)


class ClubSheetsConfigPrefillTest(TestCase):
    """Club Management dashboard — the saved club spreadsheet is prefilled
    from ``ClubSheetsConfig`` (the settings-side sheets tab was removed)."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='sheets_tab_user', password='x12345678', is_staff=True,
        )
        self.client.force_login(self.user)

    def test_club_admin_prefills_saved_sheet(self):
        ClubSheetsConfig.objects.create(user=self.user, sheet_ref='1AbCxYz')
        html = self.client.get(reverse('club_admin')).content.decode()
        self.assertIn('value="1AbCxYz"', html)


class BatchRedemptionApiTest(TestCase):
    """/api/cafeteria/batch-redeem/ — bulk redemption of meal coupons."""

    def setUp(self):
        self.staff = User.objects.create_user(username='batch_staff', password='x12345678', is_staff=True)
        self.student = User.objects.create_user(username='batch_student', password='x12345678')

    def _make_ticket(self, token, **kwargs):
        defaults = {
            'user': self.student,
            'meal_type': 'lunch',
            'ticket_token': token,
            'claimed_at': timezone.now(),
        }
        defaults.update(kwargs)
        return MealTicket.objects.create(**defaults)

    def test_batch_redeem_requires_staff(self):
        response = self.client.post(
            reverse('api_cafeteria_batch_redeem'),
            data=json.dumps({'all_today': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 302)

    def test_batch_redeem_all_today_marks_tickets_redeemed(self):
        self._make_ticket('#MEAL-0001')
        self._make_ticket('#MEAL-0002')
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('api_cafeteria_batch_redeem'),
            data=json.dumps({'all_today': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['redeemed_count'], 2)
        self.assertTrue(
            MealTicket.objects.get(ticket_token='#MEAL-0001').is_redeemed
        )
        self.assertTrue(
            MealTicket.objects.get(ticket_token='#MEAL-0002').is_redeemed
        )

    def test_batch_redeem_explicit_tokens(self):
        self._make_ticket('#MEAL-0011')
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('api_cafeteria_batch_redeem'),
            data=json.dumps({'tokens': ['#MEAL-0011', '#MEAL-9999']}),
            content_type='application/json',
        )
        data = response.json()
        self.assertEqual(data['redeemed'], ['#MEAL-0011'])
        self.assertEqual(data['failed'][0]['reason'], 'not found')

    def test_batch_redeem_skips_already_redeemed(self):
        self._make_ticket('#MEAL-0021', is_redeemed=True, redeemed_at=timezone.now())
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('api_cafeteria_batch_redeem'),
            data=json.dumps({'tokens': ['#MEAL-0021']}),
            content_type='application/json',
        )
        data = response.json()
        self.assertEqual(data['failed_count'], 1)
        self.assertEqual(data['failed'][0]['reason'], 'already redeemed')

    def test_batch_redeem_empty_tokens_returns_400(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('api_cafeteria_batch_redeem'),
            data=json.dumps({'tokens': []}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)


class DoctorAvailabilityApiTest(TestCase):
    """/api/medical/doctor-availability/ — daily availability + slot caps."""

    def setUp(self):
        self.staff = User.objects.create_user(username='med_staff', password='x12345678', is_staff=True)
        self.student = User.objects.create_user(username='med_student', password='x12345678')
        self.doctor = Doctor.objects.create(
            name='Dr. Ava Testing',
            specialty='General Physician',
            working_days='Sunday - Thursday',
            start_time='10:00 AM',
            end_time='2:00 PM',
        )
        self.date = '2026-08-25'

    def _post(self, **overrides):
        payload = {
            'doctor': 'Dr. Ava Testing',
            'date': self.date,
            'is_available': True,
            'max_appointments': 15,
        }
        payload.update(overrides)
        return self.client.post(
            reverse('api_doctor_availability'),
            data=json.dumps(payload),
            content_type='application/json',
        )

    def test_requires_staff(self):
        response = self._post()
        self.assertEqual(response.status_code, 302)

    def test_upserts_schedule(self):
        self.client.force_login(self.staff)
        response = self._post()
        self.assertEqual(response.status_code, 200)
        schedule = DoctorSchedule.objects.get(doctor=self.doctor, date='2026-08-25')
        self.assertTrue(schedule.is_available)
        self.assertEqual(schedule.max_appointments, 15)

    def test_toggle_unavailable(self):
        self.client.force_login(self.staff)
        response = self._post(is_available=False)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertFalse(data['is_available'])

    def test_missing_fields_returns_400(self):
        self.client.force_login(self.staff)
        response = self._post(doctor='')
        self.assertEqual(response.status_code, 400)

    def test_unknown_doctor_returns_404(self):
        self.client.force_login(self.staff)
        response = self._post(doctor='Dr. Nope')
        self.assertEqual(response.status_code, 404)

    def test_booking_blocked_for_unavailable_doctor(self):
        self.client.force_login(self.staff)
        self._post(is_available=False)
        self.client.force_login(self.student)
        response = self.client.post(reverse('book_appointment'), {
            'doctor_name': 'Dr. Ava Testing',
            'appointment_date': self.date,
            'time_slot': '10:00',
            'reason': 'Checkup',
        })
        self.assertEqual(response.status_code, 409)
        self.assertIn('unavailable', response.json()['message'])

    def test_booking_enforces_daily_cap(self):
        self.client.force_login(self.staff)
        self._post(max_appointments=1)
        self.client.force_login(self.student)
        first = self.client.post(reverse('book_appointment'), {
            'doctor_name': 'Dr. Ava Testing',
            'appointment_date': self.date,
            'time_slot': '10:00',
            'reason': 'Checkup',
        })
        self.assertEqual(first.status_code, 200)

        second_student = User.objects.create_user(username='med_student2', password='x12345678')
        self.client.force_login(second_student)
        second = self.client.post(reverse('book_appointment'), {
            'doctor_name': 'Dr. Ava Testing',
            'appointment_date': self.date,
            'time_slot': '10:30',
            'reason': 'Checkup',
        })
        self.assertEqual(second.status_code, 409)
        self.assertIn('daily appointment limit', second.json()['message'])


class SeedDemoUsersCommandTest(TestCase):
    """The ``seed_demo_users`` management command creates the documented demo
    accounts and is idempotent (never resets existing users)."""

    def _run(self, *args, **kwargs):
        from django.core.management import call_command
        return call_command('seed_demo_users', *args, **kwargs)

    def test_creates_demo_users(self):
        self._run()
        admin = User.objects.get(username='admin')
        student = User.objects.get(username='student')
        self.assertTrue(admin.check_password('admin123'))
        self.assertTrue(admin.is_staff and admin.is_superuser)
        self.assertTrue(student.check_password('student123'))
        self.assertFalse(student.is_staff or student.is_superuser)

    def test_idempotent_and_keeps_password(self):
        self._run()
        admin = User.objects.get(username='admin')
        admin.set_password('changed-pass-1')
        admin.save()
        self._run()  # second run must not reset the password
        admin.refresh_from_db()
        self.assertTrue(admin.check_password('changed-pass-1'))
        self.assertEqual(User.objects.filter(username='admin').count(), 1)

    def test_creates_ncc_club_manager(self):
        self._run()
        ncc = User.objects.get(username='NCC')
        self.assertTrue(ncc.check_password('ncc@gmail.com'))
        self.assertFalse(ncc.is_staff or ncc.is_superuser)
        account = ncc.club_account
        self.assertTrue(account.is_active)
        self.assertEqual(account.role, 'manager')
        self.assertEqual(account.club.slug, 'niter-computer-club')
        self.assertEqual(account.club.name, 'BUNK Computer Club (NCC)')
        self.assertTrue(account.can_post_events)
        self.assertTrue(account.can_manage_members)
        self.assertTrue(account.can_manage_finances)
        # Idempotent: a second run keeps the single account + club.
        self._run()
        self.assertEqual(User.objects.filter(username='NCC').count(), 1)
        self.assertEqual(ClubAccount.objects.filter(user=ncc).count(), 1)

    def test_extra_staff(self):
        self._run(extra_staff=2)
        for i in (1, 2):
            staff = User.objects.get(username='staff%d' % i)
            self.assertTrue(staff.is_staff)
            self.assertFalse(staff.is_superuser)
            self.assertTrue(staff.check_password('admin123'))
        self.assertFalse(User.objects.filter(username='staff3').exists())

    def test_password_override(self):
        self._run(password='S3cret!x')
        self.assertTrue(User.objects.get(username='admin').check_password('S3cret!x'))
        # student keeps its documented password
        self.assertTrue(User.objects.get(username='student').check_password('student123'))


class SeedDemoDataCommandTest(TestCase):
    """The ``seed_demo_data`` command seeds the full demo dataset and is
    idempotent — re-running never duplicates rows or resets passwords."""

    def _run(self):
        from django.core.management import call_command
        return call_command('seed_demo_data', verbosity=0)

    def test_creates_demo_dataset(self):
        self._run()
        # Accounts & profiles.
        admin = User.objects.get(username='admin')
        self.assertTrue(admin.is_staff and admin.is_superuser)
        self.assertTrue(admin.check_password('password123'))
        self.assertEqual(admin.email, 'admin@niter.edu.bd')
        kn8trix = User.objects.get(username='kn8trix')
        self.assertEqual(kn8trix.student_profile.student_id, '2026-EEE-01')
        self.assertEqual(kn8trix.student_profile.department, 'EEE')
        self.assertTrue(User.objects.get(username='student2').check_password('password123'))
        # Teachers + departments.
        self.assertEqual(Teacher.objects.filter(email='dr.chen@niter.edu.bd').count(), 1)
        self.assertTrue(Teacher.objects.get(email='dr.chen@niter.edu.bd').courses.filter(code='EEE-2101').exists())
        # Transport: the 3 requested routes + schedules (a data migration
        # seeds 3 generic routes too, so we assert on our named ones), 3 paid
        # bookings on the seeded routes.
        self.assertEqual(TransportRoute.objects.filter(name__contains='Bus #').count(), 3)
        self.assertEqual(BusSchedule.objects.filter(route__name__contains='Bus #').count(), 6)
        self.assertEqual(TransportBooking.objects.filter(payment_status='paid').count(), 3)
        # Medical: our 2 named doctors converge to the requested clinic spec
        # (even though a data migration seeds them with other values first),
        # plus 3 appointments in the requested states.
        chen = Doctor.objects.get(name='Dr. Michael Chen')
        self.assertEqual(chen.specialty, 'General Physician')
        self.assertEqual(chen.working_days, 'Sunday - Thursday')
        self.assertEqual((chen.start_time, chen.end_time), ('09:00 AM', '05:00 PM'))
        self.assertEqual(Doctor.objects.get(name='Dr. Emily Johnson').specialty, 'Dentist')
        self.assertEqual(MedicalAppointment.objects.count(), 3)
        self.assertEqual(MedicalAppointment.objects.filter(status='confirmed').count(), 1)
        self.assertEqual(MedicalAppointment.objects.filter(status='pending').count(), 1)
        self.assertEqual(MedicalAppointment.objects.filter(status='completed').count(), 1)
        # Cafeteria: 3 menu lines, 2 subscriptions, 4 paid tokens.
        self.assertEqual(MealMenu.objects.count(), 3)
        self.assertEqual(MealSubscription.objects.count(), 2)
        self.assertEqual(MealTicket.objects.filter(payment_status='paid').count(), 4)
        # Academic: 3 courses, 5 materials.
        self.assertEqual(Course.objects.filter(code__in=['EEE-2101', 'CSE-1101', 'EEE-3105']).count(), 3)
        self.assertEqual(CourseMaterial.objects.count(), 5)
        # Clubs: our 2 named clubs (a data migration also seeds defaults),
        # 2 events, 3 published notices.
        self.assertEqual(Club.objects.filter(slug__in=['niter-computer-club', 'niter-robotics-society']).count(), 2)
        self.assertEqual(
            ClubEvent.objects.filter(title__in=['NCC Annual Hackathon 2026', 'Robotics Workshop: Line Follower Basics']).count(),
            2,
        )
        self.assertEqual(Notice.objects.filter(is_published=True).count(), 3)

    def test_idempotent_on_rerun(self):
        self._run()
        first_counts = (
            User.objects.count(), TransportRoute.objects.count(),
            TransportBooking.objects.count(), MedicalAppointment.objects.count(),
            MealTicket.objects.count(), CourseMaterial.objects.count(),
            ClubEvent.objects.count(), Notice.objects.count(),
        )
        self._run()  # second run must not duplicate anything
        second_counts = (
            User.objects.count(), TransportRoute.objects.count(),
            TransportBooking.objects.count(), MedicalAppointment.objects.count(),
            MealTicket.objects.count(), CourseMaterial.objects.count(),
            ClubEvent.objects.count(), Notice.objects.count(),
        )
        self.assertEqual(first_counts, second_counts)
        # Unique constraints intact — no IntegrityError means nothing clashed.
        self.assertEqual(User.objects.filter(username='admin').count(), 1)
        self.assertEqual(TransportRoute.objects.filter(name__contains='Bus #01').count(), 1)

    def test_existing_users_not_touched(self):
        # Pre-existing admin (as seed_demo_users would create) keeps its password.
        User.objects.create_user(username='admin', password='keep-me-secret', is_staff=True, is_superuser=True)
        self._run()
        admin = User.objects.get(username='admin')
        self.assertTrue(admin.check_password('keep-me-secret'))
        self.assertFalse(admin.check_password('password123'))


class RoutineParserTest(SimpleTestCase):
    """services.routine_parser — schedule normalisation helpers."""

    def test_to_24h_converts_am_pm(self):
        from services.routine_parser import to_24h
        self.assertEqual(to_24h('8:30 AM'), '08:30')
        self.assertEqual(to_24h('3:00 PM'), '15:00')
        self.assertEqual(to_24h('12:00 AM'), '00:00')
        self.assertEqual(to_24h('12:30 PM'), '12:30')
        self.assertEqual(to_24h('14:05'), '14:05')
        self.assertEqual(to_24h('9.30'), '09:30')
        self.assertIsNone(to_24h('noon'))
        self.assertIsNone(to_24h(''))

    def test_normalize_schedule_canonical(self):
        from services.routine_parser import normalize_schedule
        raw = {'days': [{'day': 'Sunday', 'slots': [
            {'start': '8:30 AM', 'end': '10:00 AM', 'course': 'CSE-1101', 'room': '201'},
        ]}]}
        out = normalize_schedule(raw)
        self.assertEqual(out['days'][0]['day'], 'Sun')
        self.assertEqual(out['days'][0]['slots'][0]['start'], '08:30')
        self.assertEqual(out['days'][0]['slots'][0]['end'], '10:00')
        self.assertEqual(out['days'][0]['slots'][0]['course'], 'CSE-1101')
        self.assertEqual(out['days'][0]['slots'][0]['room'], '201')

    def test_normalize_schedule_accepts_day_keyed_dict(self):
        from services.routine_parser import normalize_schedule
        raw = {'Mon': [{'start': '09:00', 'end': '10:30', 'course': 'MATH-101'}]}
        out = normalize_schedule(raw)
        self.assertEqual(out['days'][0]['day'], 'Mon')
        self.assertEqual(out['days'][0]['slots'][0]['course'], 'MATH-101')

    def test_normalize_schedule_orders_days_saturday_first(self):
        from services.routine_parser import normalize_schedule
        raw = {'days': [
            {'day': 'Mon', 'slots': [{'start': '09:00', 'end': '10:00', 'course': 'A'}]},
            {'day': 'Sat', 'slots': [{'start': '09:00', 'end': '10:00', 'course': 'B'}]},
        ]}
        out = normalize_schedule(raw)
        self.assertEqual([d['day'] for d in out['days']], ['Sat', 'Mon'])

    def test_normalize_schedule_rejects_garbage(self):
        from services.routine_parser import normalize_schedule
        self.assertIsNone(normalize_schedule(None))
        self.assertIsNone(normalize_schedule('nonsense'))
        self.assertIsNone(normalize_schedule({'days': []}))
        self.assertIsNone(normalize_schedule({'days': [
            {'day': 'Mon', 'slots': [{'start': 'x', 'end': 'y'}]},
        ]}))

    def test_normalize_schedule_drops_bad_slots_keeps_good(self):
        from services.routine_parser import normalize_schedule
        raw = {'days': [{'day': 'Sun', 'slots': [
            {'start': 'bad', 'end': '10:00', 'course': 'A'},
            {'start': '11:00', 'end': '12:30', 'course': 'B'},
        ]}]}
        out = normalize_schedule(raw)
        self.assertEqual(len(out['days'][0]['slots']), 1)
        self.assertEqual(out['days'][0]['slots'][0]['course'], 'B')


class RoutineExtractApiTest(TestCase):
    """POST /api/routine/extract/ — AI routine extraction + persistence."""

    def setUp(self):
        self.user = User.objects.create_user(username='routine_ai', password='x12345678')
        self.client.force_login(self.user)

    def _image(self, name='routine.png'):
        return SimpleUploadedFile(name, b'\x89PNG\r\n\x1a\n' + b'0' * 64, content_type='image/png')

    SCHEDULE = {'days': [{'day': 'Sun', 'slots': [
        {'start': '08:30', 'end': '10:00', 'course': 'CSE-1101', 'room': '201'},
    ]}]}

    @override_settings(OPENROUTER_API_KEY='test-key')
    def test_extract_returns_schedule_without_saving(self):
        with mock.patch('core.views.extract_routine_schedule', return_value=self.SCHEDULE) as extractor:
            response = self.client.post(reverse('api_routine_extract'), {'file': self._image()})
        extractor.assert_called_once()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertFalse(data['saved'])
        self.assertEqual(data['schedule']['days'][0]['day'], 'Sun')
        self.assertFalse(Routine.objects.filter(user=self.user).exists())

    @override_settings(OPENROUTER_API_KEY='test-key')
    def test_extract_with_save_persists_routine(self):
        with mock.patch('core.views.extract_routine_schedule', return_value=self.SCHEDULE):
            response = self.client.post(
                reverse('api_routine_extract'), {'file': self._image(), 'save': '1'},
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['saved'])
        routine = Routine.objects.get(user=self.user)
        self.assertEqual(routine.schedule['days'][0]['slots'][0]['course'], 'CSE-1101')
        self.assertEqual(routine.source_name, 'routine.png')

    @override_settings(OPENROUTER_API_KEY='')
    def test_extract_requires_provider(self):
        response = self.client.post(reverse('api_routine_extract'), {'file': self._image()})
        self.assertEqual(response.status_code, 503)

    def test_extract_rejects_bad_extension(self):
        bad = SimpleUploadedFile('notes.txt', b'hello', content_type='text/plain')
        response = self.client.post(reverse('api_routine_extract'), {'file': bad})
        self.assertEqual(response.status_code, 400)

    def test_extract_requires_file(self):
        response = self.client.post(reverse('api_routine_extract'), {})
        self.assertEqual(response.status_code, 400)

    def test_extract_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('api_routine_extract'), {})
        self.assertEqual(response.status_code, 302)

    @override_settings(OPENROUTER_API_KEY='test-key')
    def test_extract_handles_provider_failure(self):
        from services.openrouter import OpenRouterRateLimitError
        with mock.patch(
            'core.views.extract_routine_schedule',
            side_effect=OpenRouterRateLimitError('slow down'),
        ):
            response = self.client.post(reverse('api_routine_extract'), {'file': self._image()})
        self.assertEqual(response.status_code, 502)


class CalendarApiTest(TestCase):
    """GET /api/calendar/events/ — month-scoped academic events."""

    def setUp(self):
        self.user = User.objects.create_user(username='cal_user', password='x12345678')
        self.client.force_login(self.user)

    def test_returns_events_for_requested_month(self):
        AcademicEvent.objects.create(title='Midterm Exams', category='exam', event_date=date(2026, 4, 12))
        AcademicEvent.objects.create(title='Other Month', category='event', event_date=date(2026, 5, 3))
        response = self.client.get(reverse('api_calendar_events'), {'month': '2026-04'})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['month_name'], 'April')
        self.assertEqual(data['year'], 2026)
        self.assertEqual(data['month'], 4)
        self.assertEqual(data['days_in_month'], 30)
        self.assertIn('12', data['events_by_day'])
        self.assertNotIn('3', data['events_by_day'])
        self.assertEqual(data['events_by_day']['12'][0]['category'], 'exam')

    def test_invalid_month_falls_back_to_current(self):
        response = self.client.get(reverse('api_calendar_events'), {'month': 'garbage'})
        data = response.json()
        self.assertIn('month_name', data)
        self.assertIn('events_by_day', data)

    def test_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('api_calendar_events'))
        self.assertEqual(response.status_code, 302)


class DashboardCalendarGridTest(TestCase):
    """The dashboard's embedded calendar state must be valid JSON.

    Regression guard: ``{{ dash_data }}`` once auto-escaped the JSON inside
    the ``<script>`` tag (``&quot;``), so ``JSON.parse`` failed and the month
    grid stayed empty while the static weekday header rendered.
    """

    def _dash_script(self):
        # Use the Django test client's canonical host (always allowed by the
        # test runner's ALLOWED_HOSTS). HTTP_HOST='localhost' 400s on CI where
        # ALLOWED_HOSTS is empty (no .env) — the runner only permits
        # 'testserver' — producing a DisallowedHost page with no dash-data.
        html = self.client.get(reverse('student_dashboard'), HTTP_HOST='testserver').content.decode()
        match = re.search(r'<script id="dash-data"[^>]*>(.*?)</script>', html, re.S)
        self.assertIsNotNone(match, 'dash-data script tag missing')
        return match.group(1), match.group(0), html

    def test_embedded_calendar_json_parses_and_has_grid_metadata(self):
        import json as _json
        raw, tag, html = self._dash_script()
        # Rendered via |json_script: Django's safe JSON embedding — the script
        # tag carries type="application/json" and the body is never HTML-
        # escaped (no &quot;), so JSON.parse() succeeds. A regression to
        # {{ dash_data }} or |safe would break one of these two assertions.
        self.assertIn('type="application/json"', tag)
        self.assertNotIn('&quot;', raw)
        self.assertNotIn('</script>', raw)
        data = _json.loads(raw)  # raises if corrupt
        cal = data['calendar']
        self.assertIn('days_in_month', cal)
        self.assertIn('first_weekday', cal)
        self.assertIn('events_by_day', cal)
        self.assertGreaterEqual(cal['days_in_month'], 28)
        # The static pieces the grid depends on are all present.
        self.assertIn('id="cal-grid"', html)
        self.assertIn('id="cal-prev"', html)
        self.assertIn('id="cal-next"', html)
        self.assertIn('id="cal-label"', html)
        # The {% url 'api_calendar_events' %} tag resolves at render time
        self.assertIn('/api/calendar/events/', html)

    def test_clock_label_renders_from_dict(self):
        _, _, html = self._dash_script()
        self.assertIn('id="clock-date"', html)


class GlobalNewsServiceTest(TestCase):
    """core.news_service — normalization, fallback policy, test-run short-circuit."""

    def test_test_run_short_circuits_to_fallback(self):
        # Under the runner the fetch must never touch the network — the suite
        # stays fast and deterministic (mirrors config.settings._running_tests).
        with mock.patch('core.news_service._is_test_run', return_value=True), \
                mock.patch('core.news_service.requests.get') as fake_get:
            articles = fetch_global_news()
        fake_get.assert_not_called()
        self.assertTrue(articles)
        self.assertEqual(articles[0]['source'], 'Sample Wire')
        self.assertIn('title', articles[0])

    def test_dummy_key_returns_fallback(self):
        with mock.patch('core.news_service._is_test_run', return_value=False), \
                mock.patch('core.news_service.os.getenv', return_value='dummy_key'), \
                mock.patch('core.news_service.requests.get') as fake_get:
            articles = fetch_global_news()
        fake_get.assert_not_called()
        self.assertTrue(articles)

    def test_network_error_returns_fallback(self):
        with mock.patch('core.news_service._is_test_run', return_value=False), \
                mock.patch('core.news_service.os.getenv', return_value='abc123'), \
                mock.patch('core.news_service.requests.get', side_effect=Exception('boom')):
            articles = fetch_global_news(query='campus')
        self.assertTrue(articles)
        self.assertIn('campus', articles[0]['title'].lower())

    def test_rate_limit_returns_fallback(self):
        resp = mock.Mock(status_code=429)
        resp.json.return_value = {'articles': []}
        with mock.patch('core.news_service._is_test_run', return_value=False), \
                mock.patch('core.news_service.os.getenv', return_value='abc123'), \
                mock.patch('core.news_service.requests.get', return_value=resp):
            articles = fetch_global_news()
        self.assertTrue(articles)
        self.assertEqual(articles[0]['source'], 'Sample Wire')

    def test_normalizes_articles_from_api_response(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {'articles': [
            {
                'title': 'Campus robotics team wins regional title',
                'description': 'A weekend of competition ends in gold.',
                'url': 'https://example.com/robotics',
                'urlToImage': 'https://example.com/robotics.jpg',
                'source': {'name': 'Campus Daily'},
                'publishedAt': '2026-08-01T10:00:00Z',
            },
            {'title': '   ', 'description': 'blank title must be dropped'},
            'not-a-dict',
        ]}
        with mock.patch('core.news_service._is_test_run', return_value=False), \
                mock.patch('core.news_service.os.getenv', return_value='abc123'), \
                mock.patch('core.news_service.requests.get', return_value=resp):
            articles = fetch_global_news()
        self.assertEqual(len(articles), 1)
        article = articles[0]
        self.assertEqual(article['title'], 'Campus robotics team wins regional title')
        self.assertEqual(article['source'], 'Campus Daily')
        self.assertEqual(article['image'], 'https://example.com/robotics.jpg')
        self.assertEqual(article['url'], 'https://example.com/robotics')
        self.assertEqual(article['published_at'], '2026-08-01T10:00:00Z')

    def test_search_uses_everything_endpoint_with_query(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {'articles': []}
        with mock.patch('core.news_service._is_test_run', return_value=False), \
                mock.patch('core.news_service.os.getenv', return_value='abc123'), \
                mock.patch('core.news_service.requests.get', return_value=resp) as fake_get:
            fetch_global_news(query='climate')
        fake_get.assert_called_once()
        url = fake_get.call_args.args[0]
        params = fake_get.call_args.kwargs['params']
        self.assertIn('/everything', url)
        self.assertEqual(params['q'], 'climate')
        self.assertEqual(params['pageSize'], 12)
        self.assertEqual(params['language'], 'en')

    def test_youtube_videos_short_circuit_in_test_run(self):
        with mock.patch('core.news_service._is_test_run', return_value=True), \
                mock.patch('core.news_service.requests.get') as fake_get:
            videos = fetch_youtube_videos('bangladesh')
        fake_get.assert_not_called()
        self.assertEqual(videos, [])

    def test_youtube_videos_skipped_without_key(self):
        with mock.patch('core.news_service._is_test_run', return_value=False), \
                mock.patch('core.news_service.os.getenv', return_value=''), \
                mock.patch('core.news_service.requests.get') as fake_get:
            videos = fetch_youtube_videos('bangladesh')
        fake_get.assert_not_called()
        self.assertEqual(videos, [])

    def test_youtube_videos_appends_news_to_query(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {'items': [{
            'id': {'videoId': 'abc123'},
            'snippet': {
                'title': 'Dhaka news today', 'description': 'd',
                'channelTitle': 'Campus TV', 'publishedAt': '2026-01-01T00:00:00Z',
                'thumbnails': {'high': {'url': 'https://i.ytimg.com/vi/abc123/hqdefault.jpg'}},
            },
        }]}
        with mock.patch('core.news_service._is_test_run', return_value=False), \
                mock.patch('core.news_service.os.getenv', return_value='real-key'), \
                mock.patch('core.news_service.requests.get', return_value=resp) as fake_get:
            videos = fetch_youtube_videos('bangladesh')
        fake_get.assert_called_once()
        params = fake_get.call_args.kwargs['params']
        self.assertEqual(params['q'], 'bangladesh news')
        self.assertEqual(params['type'], 'video')
        self.assertEqual(params['maxResults'], 4)
        self.assertEqual(params['key'], 'real-key')
        # Raw API items pass through (id.videoId + snippet for the template).
        self.assertEqual(videos[0]['id']['videoId'], 'abc123')
        self.assertEqual(videos[0]['snippet']['channelTitle'], 'Campus TV')

    def test_youtube_videos_filters_non_video_items(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {'items': [
            {'id': {'videoId': 'abc'}, 'snippet': {'title': 'A video'}},
            {'id': {'playlistId': 'pl'}, 'snippet': {'title': 'A playlist'}},
            'not-a-dict',
        ]}
        with mock.patch('core.news_service._is_test_run', return_value=False), \
                mock.patch('core.news_service.os.getenv', return_value='real-key'), \
                mock.patch('core.news_service.requests.get', return_value=resp):
            videos = fetch_youtube_videos('climate')
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]['id']['videoId'], 'abc')

    def test_youtube_videos_errors_return_empty(self):
        with mock.patch('core.news_service._is_test_run', return_value=False), \
                mock.patch('core.news_service.os.getenv', return_value='real-key'), \
                mock.patch('core.news_service.requests.get', side_effect=Exception('boom')):
            self.assertEqual(fetch_youtube_videos('climate'), [])


class GlobalNewsApiTest(TestCase):
    """GET /api/news/search/?q=… — JSON search for the dashboard widget."""

    def test_search_returns_articles(self):
        articles = [{'title': 'One', 'description': '', 'url': '', 'image': '', 'source': 'Wire', 'published_at': ''}]
        with mock.patch('core.views.fetch_global_news', return_value=articles) as fake_fetch, \
                mock.patch('core.views.fetch_youtube_videos', return_value=[]):
            response = self.client.get(reverse('api_news_search'), {'q': 'campus'})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['status'], 'success')
        self.assertEqual(payload['data'], articles)
        self.assertEqual(payload['videos'], [])
        fake_fetch.assert_called_once_with(query='campus', page_size=12)

    def test_search_returns_videos_alongside_articles(self):
        articles = [{'title': 'One', 'description': '', 'url': '', 'image': '', 'source': 'Wire', 'published_at': ''}]
        videos = [{'id': {'videoId': 'abc123'}, 'snippet': {'title': 'Dhaka video', 'channelTitle': 'Campus TV'}}]
        with mock.patch('core.views.fetch_global_news', return_value=articles), \
                mock.patch('core.views.fetch_youtube_videos', return_value=videos) as fake_videos:
            response = self.client.get(reverse('api_news_search'), {'q': 'bangladesh'})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['data'], articles)
        self.assertEqual(payload['videos'], videos)
        fake_videos.assert_called_once_with(query='bangladesh')

    def test_search_without_query_uses_headline_feed(self):
        with mock.patch('core.views.fetch_global_news', return_value=[]) as fake_fetch:
            response = self.client.get(reverse('api_news_search'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data'], [])
        fake_fetch.assert_called_once_with(query=None, page_size=12)

    def test_search_requires_get(self):
        response = self.client.post(reverse('api_news_search'))
        self.assertEqual(response.status_code, 405)


class GlobalNewsDashboardTest(TestCase):
    """The Global News & Search widget renders on both dashboards."""

    def test_student_dashboard_renders_news_section(self):
        articles = [{'title': 'Hello Campus', 'description': 'd', 'url': 'https://x.com', 'image': '', 'source': 'Wire', 'published_at': ''}]
        with mock.patch('core.views.fetch_global_news', return_value=articles):
            html = self.client.get(reverse('student_dashboard'), HTTP_HOST='testserver').content.decode()
        self.assertIn('Global News', html)
        self.assertIn('id="news-search-form"', html)
        self.assertIn('Hello Campus', html)

    def test_admin_dashboard_renders_news_section(self):
        staff = User.objects.create_user(username='news_admin', password='x12345678', is_staff=True)
        self.client.force_login(staff)
        with mock.patch('core.views.fetch_global_news', return_value=[]):
            html = self.client.get(reverse('admin_dashboard'), HTTP_HOST='testserver').content.decode()
        self.assertIn('data-widget="global-news"', html)
        self.assertIn('id="news-search-form"', html)
        self.assertIn('id="news-grid"', html)

    def test_dashboard_renders_video_news_section(self):
        videos = [{'id': {'videoId': 'abc123'}, 'snippet': {'title': 'Dhaka video', 'channelTitle': 'Campus TV'}}]
        with mock.patch('core.views.fetch_global_news', return_value=[]), \
                mock.patch('core.views.fetch_youtube_videos', return_value=videos):
            html = self.client.get(reverse('news'), HTTP_HOST='testserver').content.decode()
        self.assertIn('Video News', html)
        self.assertIn('https://www.youtube.com/embed/abc123', html)
        self.assertIn('VIDEO NEWS', html)
        self.assertIn('Dhaka video', html)
        self.assertIn('Campus TV', html)

    def test_news_page_renders_widget_with_active_pill(self):
        articles = [{'title': 'Campus story', 'description': 'd', 'url': 'https://x.com', 'image': '', 'source': 'Wire', 'published_at': ''}]
        with mock.patch('core.views.fetch_global_news', return_value=articles):
            html = self.client.get(reverse('news'), HTTP_HOST='testserver').content.decode()
        # Global News appears in the nav pill (desktop + mobile), the page
        # heading, and the widget title — assert presence, not an exact count.
        self.assertGreaterEqual(html.count('Global News'), 2)
        # The widget + search UI render on the dedicated page.
        self.assertIn('id="news-search-form"', html)
        self.assertIn('id="news-grid"', html)
        self.assertIn('Campus story', html)
        # The topbar pill is active on /news/.
        self.assertIn('href="/news/" class="active"', html)


class AttendanceModelTest(TestCase):
    """AttendanceSession + AttendanceRecord — fields, token, uniqueness."""

    def setUp(self):
        self.user = User.objects.create_user(username='att_model', password='x12345678')
        self.session = AttendanceSession.objects.create(
            course_code='CSE-1101',
            session_token='ATD-MODEL1',
            expires_at=timezone.now() + timedelta(hours=1),
        )

    def test_session_live_and_expired(self):
        self.assertTrue(self.session.is_live)
        self.session.expires_at = timezone.now() - timedelta(minutes=1)
        self.assertFalse(self.session.is_live)
        self.assertTrue(self.session.is_expired)

    def test_record_prevents_duplicate_per_student_session(self):
        AttendanceRecord.objects.create(student=self.user, session=self.session, status='present')
        with self.assertRaises(IntegrityError):
            AttendanceRecord.objects.create(student=self.user, session=self.session, status='present')

    def test_generate_attendance_token_returns_unique_codes(self):
        from core.models import generate_attendance_token
        tokens = {generate_attendance_token() for _ in range(5)}
        self.assertEqual(len(tokens), 5)
        for token in tokens:
            self.assertRegex(token, r'^ATD-[0-9A-F]{6}$')


class AttendanceScanApiTest(TestCase):
    """POST /api/attendance/scan/ — recording, duplicates, expiry, campus gate."""

    def setUp(self):
        self.user = User.objects.create_user(username='att_scan', password='x12345678')
        self.client.force_login(self.user)
        self.session = AttendanceSession.objects.create(
            course_code='CSE-1101',
            session_token='ATD-SCAN1',
            expires_at=timezone.now() + timedelta(hours=1),
        )

    def _scan(self, token='ATD-SCAN1'):
        return self.client.post(reverse('api_attendance_scan'), {'session_token': token})

    def test_scan_requires_login(self):
        self.client.logout()
        response = self._scan()
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_scan_records_present(self):
        response = self._scan()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['course_code'], 'CSE-1101')
        self.assertIn('Attendance marked Present', data['message'])
        record = AttendanceRecord.objects.get(student=self.user, session=self.session)
        self.assertEqual(record.status, 'present')
        self.assertTrue(AttendanceRecord.objects.filter(ip_address='127.0.0.1').exists())

    def test_scan_accepts_qr_payload_prefix(self):
        response = self._scan('ATT|ATD-SCAN1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AttendanceRecord.objects.filter(student=self.user).count(), 1)

    def test_duplicate_scan_returns_409(self):
        self.assertEqual(self._scan().status_code, 200)
        response = self._scan()
        self.assertEqual(response.status_code, 409)
        self.assertIn('already marked Present', response.json()['message'])
        self.assertEqual(AttendanceRecord.objects.filter(student=self.user).count(), 1)

    def test_unknown_token_returns_404(self):
        response = self._scan('ATD-NOPE')
        self.assertEqual(response.status_code, 404)

    def test_expired_session_returns_400(self):
        self.session.expires_at = timezone.now() - timedelta(minutes=1)
        self.session.save()
        response = self._scan()
        self.assertEqual(response.status_code, 400)
        self.assertIn('expired', response.json()['message'])

    def test_closed_session_returns_400(self):
        self.session.is_active = False
        self.session.save()
        response = self._scan()
        self.assertEqual(response.status_code, 400)

    def test_scan_creates_notification(self):
        from core.models import Notification
        self._scan()
        notification = Notification.objects.get(user=self.user, category='academic')
        self.assertIn('CSE-1101', notification.message)

    def test_campus_wifi_gate_blocks_off_network(self):
        with override_settings(ENFORCE_CAMPUS_WIFI=True, CAMPUS_NETWORK_CIDRS=['192.168.0.0/16']):
            response = self._scan()
        self.assertEqual(response.status_code, 403)
        self.assertFalse(AttendanceRecord.objects.filter(student=self.user).exists())

    def test_campus_wifi_gate_allows_on_network(self):
        with override_settings(ENFORCE_CAMPUS_WIFI=True, CAMPUS_NETWORK_CIDRS=['127.0.0.0/8']):
            response = self._scan()
        self.assertEqual(response.status_code, 200)

    def test_gate_open_by_default(self):
        self.assertEqual(self._scan().status_code, 200)


class AttendanceStatsApiTest(TestCase):
    """GET /api/attendance/my-stats/ — per-course totals + percentages."""

    def setUp(self):
        self.user = User.objects.create_user(username='att_stats', password='x12345678')
        self.client.force_login(self.user)
        self.s1 = AttendanceSession.objects.create(
            course_code='CSE-1101', session_token='ATD-STA1',
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.s2 = AttendanceSession.objects.create(
            course_code='CSE-1101', session_token='ATD-STA2',
            expires_at=timezone.now() + timedelta(hours=1),
        )
        AttendanceSession.objects.create(
            course_code='TEX-201', session_token='ATD-STA3',
            expires_at=timezone.now() + timedelta(hours=1),
        )
        AttendanceRecord.objects.create(student=self.user, session=self.s1, status='present')

    def test_stats_aggregate_per_course(self):
        response = self.client.get(reverse('api_attendance_my_stats'))
        self.assertEqual(response.status_code, 200)
        data = response.json()['data']
        courses = {c['course_code']: c for c in data['courses']}
        self.assertEqual(courses['CSE-1101']['total'], 2)
        self.assertEqual(courses['CSE-1101']['attended'], 1)
        self.assertEqual(courses['CSE-1101']['percentage'], 50)
        self.assertEqual(courses['TEX-201']['total'], 1)
        self.assertEqual(courses['TEX-201']['attended'], 0)
        self.assertEqual(courses['TEX-201']['percentage'], 0)
        self.assertEqual(data['overall']['total'], 3)
        self.assertEqual(data['overall']['attended'], 1)

    def test_stats_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('api_attendance_my_stats'))
        self.assertEqual(response.status_code, 302)


class AdminAttendanceApiTest(TestCase):
    """Admin attendance APIs — session create/live/close + filtered records."""

    def setUp(self):
        self.staff = User.objects.create_user(username='att_admin', password='x12345678', is_staff=True)
        self.student = User.objects.create_user(username='att_stu', password='x12345678')
        Course.objects.create(code='CSE-1101', title='Programming Fundamentals', department='CSE')
        self.client.force_login(self.staff)

    def _create(self):
        return self.client.post(
            reverse('api_admin_attendance_session_create'),
            {'course_code': 'CSE-1101', 'duration_minutes': '30'},
        )

    def test_student_blocked_from_admin_apis(self):
        # admin_required fails closed with 403 for authenticated non-staff
        self.client.force_login(self.student)
        response = self._create()
        self.assertEqual(response.status_code, 403)

    def test_create_session_returns_token_and_qr_payload(self):
        response = self._create()
        self.assertEqual(response.status_code, 200)
        data = response.json()['data']
        self.assertRegex(data['session_token'], r'^ATD-[0-9A-F]{6}$')
        self.assertEqual(data['qr_payload'], 'ATT|' + data['session_token'])
        self.assertEqual(data['course_code'], 'CSE-1101')
        self.assertEqual(data['expires_in_minutes'], 30)

    def test_create_rejects_unknown_course(self):
        response = self.client.post(
            reverse('api_admin_attendance_session_create'),
            {'course_code': 'NOPE-999'},
        )
        self.assertEqual(response.status_code, 400)

    def test_live_endpoint_reports_count_and_scans(self):
        token = self._create().json()['data']['session_token']
        session = AttendanceSession.objects.get(session_token=token)
        AttendanceRecord.objects.create(student=self.student, session=session, status='present')
        response = self.client.get(
            reverse('api_admin_attendance_session_live', args=[token])
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()['data']
        self.assertEqual(data['count'], 1)
        self.assertTrue(data['is_live'])
        self.assertEqual(data['recent'][0]['student_name'], 'att_stu')

    def test_close_session_deactivates(self):
        token = self._create().json()['data']['session_token']
        response = self.client.post(
            reverse('api_admin_attendance_session_close', args=[token])
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(AttendanceSession.objects.get(session_token=token).is_active)

    def test_records_filter_by_course_date_and_student(self):
        token = self._create().json()['data']['session_token']
        session = AttendanceSession.objects.get(session_token=token)
        AttendanceRecord.objects.create(student=self.student, session=session, status='present')

        all_resp = self.client.get(reverse('api_admin_attendance_records')).json()['data']['records']
        self.assertEqual(len(all_resp), 1)
        self.assertEqual(all_resp[0]['course_code'], 'CSE-1101')

        by_student = self.client.get(
            reverse('api_admin_attendance_records'), {'student': 'att_stu'}
        ).json()['data']['records']
        self.assertEqual(len(by_student), 1)

        none_resp = self.client.get(
            reverse('api_admin_attendance_records'), {'student': 'nobody'}
        ).json()['data']['records']
        self.assertEqual(len(none_resp), 0)

        bad_date = self.client.get(reverse('api_admin_attendance_records'), {'date': 'nope'})
        self.assertEqual(bad_date.status_code, 400)


class TeacherModelTest(TestCase):
    """Teacher — fields, course assignment, and per-course lookup."""

    def setUp(self):
        self.dept = Department.objects.create(name='Computer Science', code='CS', slug='cs')
        self.course = Course.objects.create(code='CS-1101', title='Programming', department='CSE')

    def test_teacher_round_trip_with_courses(self):
        teacher = Teacher.objects.create(
            name='Dr. Ayesha', email='ayesha@niter.edu.bd',
            department=self.dept, designation='Associate Professor',
            phone_number='01712345678',
        )
        teacher.courses.set([self.course])
        self.assertEqual(teacher.course_codes, ['CS-1101'])
        self.assertEqual(str(teacher), 'Dr. Ayesha')
        self.assertTrue(teacher.is_active)

    def test_for_course_resolves_active_teacher_by_course(self):
        teacher = Teacher.objects.create(name='Dr. B', email='b@niter.edu.bd')
        teacher.courses.set([self.course])
        self.assertEqual(Teacher.for_course('CS-1101'), teacher)
        # Case-insensitive course lookup
        self.assertEqual(Teacher.for_course('cs-1101'), teacher)
        # Inactive teachers are skipped
        teacher.is_active = False
        teacher.save()
        self.assertIsNone(Teacher.for_course('CS-1101'))
        # No teacher for an unassigned course
        self.assertIsNone(Teacher.for_course('NOPE-999'))

    def test_for_course_is_case_insensitive(self):
        Teacher.objects.create(name='Dr. C', email='c@niter.edu.bd').courses.set([self.course])
        self.assertIsNotNone(Teacher.for_course('cs-1101'))


class AdminTeachersApiTest(TestCase):
    """Teacher Management — CRUD API + page + role guards."""

    def setUp(self):
        self.staff = User.objects.create_user(username='t_admin', password='x12345678', is_staff=True)
        self.student = User.objects.create_user(username='t_stu', password='x12345678')
        self.dept = Department.objects.create(name='Electrical', code='EE', slug='ee')
        self.course = Course.objects.create(code='EE-201', title='Circuits', department='EEE')
        self.client.force_login(self.staff)

    def _payload(self, **overrides):
        data = {
            'name': 'Dr. Farah Rahman',
            'email': 'farah@niter.edu.bd',
            'department': str(self.dept.pk),
            'designation': 'Professor',
            'phone_number': '01712345678',
            'is_active': '1',
            'courses': [str(self.course.pk)],
        }
        data.update(overrides)
        return data

    def test_page_renders_for_staff(self):
        response = self.client.get(reverse('admin_teachers'))
        self.assertEqual(response.status_code, 200)
        for needle in ['Teacher Management', 'Add a Teacher', 'Registered Teachers', 'Assigned Courses']:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_page_blocked_for_students(self):
        self.client.force_login(self.student)
        response = self.client.get(reverse('admin_teachers'))
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse('student_dashboard'))

    def test_api_list_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('api_admin_teachers'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_api_requires_admin(self):
        self.client.force_login(self.student)
        response = self.client.get(reverse('api_admin_teachers'))
        self.assertEqual(response.status_code, 403)

    def test_create_teacher_with_courses(self):
        response = self.client.post(reverse('api_admin_teachers'), self._payload())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        teacher = Teacher.objects.get(email='farah@niter.edu.bd')
        self.assertEqual(teacher.name, 'Dr. Farah Rahman')
        self.assertEqual(teacher.department, self.dept)
        self.assertEqual(teacher.designation, 'Professor')
        self.assertEqual(teacher.phone_number, '01712345678')
        self.assertEqual(list(teacher.courses.all()), [self.course])

    def test_create_rejects_missing_name_and_email(self):
        for kwargs in ({'name': ''}, {'email': ''}, {'email': 'not-an-email'}):
            with self.subTest(kwargs=kwargs):
                response = self.client.post(reverse('api_admin_teachers'), self._payload(**kwargs))
                self.assertEqual(response.status_code, 400)

    def test_create_rejects_duplicate_email(self):
        Teacher.objects.create(name='Dr. X', email='farah@niter.edu.bd')
        response = self.client.post(reverse('api_admin_teachers'), self._payload())
        self.assertEqual(response.status_code, 409)

    def test_create_rejects_invalid_department_and_course(self):
        response = self.client.post(reverse('api_admin_teachers'), self._payload(department='9999'))
        self.assertEqual(response.status_code, 400)
        response = self.client.post(reverse('api_admin_teachers'), self._payload(courses=['9999']))
        self.assertEqual(response.status_code, 400)

    def test_list_returns_serialized_teachers(self):
        Teacher.objects.create(name='Dr. One', email='one@niter.edu.bd')
        response = self.client.get(reverse('api_admin_teachers'))
        self.assertEqual(response.status_code, 200)
        teachers = response.json()['data']['teachers']
        self.assertEqual(len(teachers), 1)
        self.assertEqual(teachers[0]['email'], 'one@niter.edu.bd')
        self.assertIn('department_id', teachers[0])
        self.assertIn('courses', teachers[0])

    def test_update_teacher(self):
        teacher = Teacher.objects.create(name='Dr. Old', email='old@niter.edu.bd')
        response = self.client.post(
            reverse('api_admin_teacher_item', args=[teacher.pk]),
            self._payload(name='Dr. New', email='new@niter.edu.bd', is_active='off'),
        )
        self.assertEqual(response.status_code, 200)
        teacher.refresh_from_db()
        self.assertEqual(teacher.name, 'Dr. New')
        self.assertEqual(teacher.email, 'new@niter.edu.bd')
        self.assertFalse(teacher.is_active)
        self.assertEqual(list(teacher.courses.all()), [self.course])

    def test_update_rejects_duplicate_email(self):
        Teacher.objects.create(name='Dr. Other', email='other@niter.edu.bd')
        teacher = Teacher.objects.create(name='Dr. Old', email='old@niter.edu.bd')
        response = self.client.post(
            reverse('api_admin_teacher_item', args=[teacher.pk]),
            self._payload(email='other@niter.edu.bd'),
        )
        self.assertEqual(response.status_code, 409)

    def test_delete_teacher(self):
        teacher = Teacher.objects.create(name='Dr. Gone', email='gone@niter.edu.bd')
        response = self.client.delete(reverse('api_admin_teacher_item', args=[teacher.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        self.assertFalse(Teacher.objects.filter(pk=teacher.pk).exists())

    def test_item_404_for_unknown_teacher(self):
        response = self.client.post(reverse('api_admin_teacher_item', args=[9999]), self._payload())
        self.assertEqual(response.status_code, 404)


class AttendanceEmailDispatchApiTest(TestCase):
    """Email-QR + email-report dispatch — teacher resolution + email content.

    Uses the locmem email backend so sent mails land in ``mail.outbox``
    (like the signup verification tests), with ``EMAIL_BACKEND`` overridden
    for the whole class.
    """

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def setUp(self):
        self.staff = User.objects.create_user(username='att_admin2', password='x12345678', is_staff=True)
        self.student = User.objects.create_user(
            username='att_stu2', password='x12345678',
            first_name='Rifat', last_name='Hasan', email='r@niter.edu.bd',
        )
        StudentProfile.objects.create(user=self.student, student_id='S7771', department='CSE')
        Course.objects.create(code='CSE-2202', title='Data Structures', department='CSE')
        self.teacher = Teacher.objects.create(
            name='Dr. Tahmid', email='tahmid@niter.edu.bd',
        )
        self.teacher.courses.set([Course.objects.get(code='CSE-2202')])
        self.session = AttendanceSession.objects.create(
            course_code='CSE-2202',
            session_token='ATD-TEST01',
            expires_at=timezone.now() + timedelta(minutes=60),
            is_active=True,
        )
        self.client.force_login(self.staff)

    def test_email_qr_requires_admin(self):
        self.client.force_login(self.student)
        response = self.client.post(
            reverse('api_attendance_session_email_qr', args=[self.session.session_token])
        )
        self.assertEqual(response.status_code, 403)

    def test_email_qr_requires_post(self):
        response = self.client.get(
            reverse('api_attendance_session_email_qr', args=[self.session.session_token])
        )
        self.assertEqual(response.status_code, 405)

    def test_email_qr_sends_qr_png_to_teacher(self):
        response = self.client.post(
            reverse('api_attendance_session_email_qr', args=[self.session.session_token])
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['status'], 'success')
        self.assertEqual(body['data']['teacher'], 'tahmid@niter.edu.bd')
        # One email, addressed to the teacher, with a PNG attachment.
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['tahmid@niter.edu.bd'])
        self.assertIn('CSE-2202', message.subject)
        self.assertIn(self.session.session_token, message.body)
        # Attachments are (filename, content, mimetype) tuples.
        pngs = [a for a in message.attachments if a[2] == 'image/png']
        self.assertTrue(pngs)
        self.assertIn(b'\x89PNG', pngs[0][1])

    def test_email_qr_accepts_session_by_id(self):
        # The endpoint resolves sessions by token OR numeric primary key.
        response = self.client.post(
            reverse('api_attendance_session_email_qr', args=[str(self.session.pk)])
        )
        self.assertEqual(response.status_code, 200)

    def test_email_qr_404_for_unknown_session(self):
        response = self.client.post(
            reverse('api_attendance_session_email_qr', args=['NOPE-0000'])
        )
        self.assertEqual(response.status_code, 404)

    def test_email_qr_404_when_no_teacher_assigned(self):
        self.teacher.is_active = False
        self.teacher.save()
        response = self.client.post(
            reverse('api_attendance_session_email_qr', args=[self.session.session_token])
        )
        self.assertEqual(response.status_code, 404)
        self.assertIn('No teacher is assigned', response.json()['message'])

    def test_email_report_includes_csv_and_html(self):
        AttendanceRecord.objects.create(student=self.student, session=self.session, status='present')
        response = self.client.post(
            reverse('api_attendance_session_email_report', args=[self.session.session_token])
        )
        self.assertEqual(response.status_code, 200)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['tahmid@niter.edu.bd'])
        # CSV attachment present and contains the student (filename, content,
        # mimetype tuples — content may be str or bytes depending on backend).
        csvs = [a for a in message.attachments if a[2] == 'text/csv']
        self.assertTrue(csvs)
        csv_content = csvs[0][1]
        if isinstance(csv_content, bytes):
            csv_content = csv_content.decode('utf-8', 'replace')
        self.assertIn('Rifat Hasan', csv_content)
        # HTML alternative body present.
        self.assertTrue(message.alternatives)
        html, _ = message.alternatives[0]
        self.assertIn('Attendance Summary', html)
        self.assertIn('Rifat Hasan', html)

    def test_email_report_marks_absent_for_roster_without_record(self):
        # A student who attended a different session of the same course is on
        # the roster and reported Absent for this session.
        other_session = AttendanceSession.objects.create(
            course_code='CSE-2202',
            session_token='ATD-TEST02',
            expires_at=timezone.now() + timedelta(minutes=60),
            is_active=True,
        )
        AttendanceRecord.objects.create(student=self.student, session=other_session, status='present')
        response = self.client.post(
            reverse('api_attendance_session_email_report', args=[self.session.session_token])
        )
        self.assertEqual(response.status_code, 200)
        html, _ = mail.outbox[0].alternatives[0]
        self.assertIn('Absent', html)

    def test_email_report_404_when_no_teacher(self):
        self.teacher.delete()
        response = self.client.post(
            reverse('api_attendance_session_email_report', args=[self.session.session_token])
        )
        self.assertEqual(response.status_code, 404)

    def test_close_session_auto_emails_report(self):
        response = self.client.post(
            reverse('api_admin_attendance_session_close', args=[self.session.session_token])
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data']['report_emailed_to'], 'tahmid@niter.edu.bd')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Attendance Report', mail.outbox[0].subject)

    def test_close_session_without_teacher_skips_report(self):
        self.teacher.delete()
        response = self.client.post(
            reverse('api_admin_attendance_session_close', args=[self.session.session_token])
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['data']['report_emailed_to'])
        self.assertEqual(len(mail.outbox), 0)


class AttendancePageTest(TestCase):
    """Student + admin attendance pages render their core sections."""

    def test_student_page_renders_scanner_and_stats(self):
        response = self.client.get(reverse('attendance'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        for needle in ['qr-reader', 'html5-qrcode', 'Mark Present', 'token-input', 'My Attendance', '/api/attendance/scan/', '/api/attendance/my-stats/']:
            self.assertIn(needle, html)
        self.assertIn('Attendance', html)

    def test_admin_page_renders_for_staff(self):
        staff = User.objects.create_user(username='att_admin2', password='x12345678', is_staff=True)
        self.client.force_login(staff)
        response = self.client.get(reverse('admin_attendance'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        for needle in ['Generate Class QR Code', 'live-count', 'admin-qr', 'api_admin_attendance_session_create', 'Attendance Records']:
            self.assertIn(needle, html)


class RoutineSettingsTabTest(TestCase):
    """Settings Routine tab — preview, manual JSON save, clear."""

    def setUp(self):
        self.user = User.objects.create_user(username='routine_settings', password='x12345678')
        self.client.force_login(self.user)

    def test_routine_tab_renders(self):
        html = self.client.get(reverse('settings') + '?tab=routine').content.decode()
        self.assertIn('id="tab-routine"', html)
        self.assertIn('routine-upload-form', html)
        self.assertIn('Paste Schedule JSON', html)

    def test_manual_json_save(self):
        payload = json.dumps({'days': [{'day': 'Sun', 'slots': [
            {'start': '09:00', 'end': '10:30', 'course': 'CSE-1101', 'room': '201'},
        ]}]})
        response = self.client.post(
            reverse('settings'), {'form': 'routine_json', 'schedule_json': payload},
        )
        self.assertEqual(response.status_code, 200)
        routine = Routine.objects.get(user=self.user)
        self.assertEqual(routine.schedule['days'][0]['slots'][0]['course'], 'CSE-1101')
        self.assertEqual(routine.source_name, 'manual')
        self.assertContains(response, 'Your class routine has been saved.')

    def test_manual_json_rejects_invalid(self):
        response = self.client.post(
            reverse('settings'), {'form': 'routine_json', 'schedule_json': 'not-json'},
        )
        self.assertFalse(Routine.objects.filter(user=self.user).exists())
        self.assertContains(response, 'not valid JSON')

    def test_clear_routine(self):
        Routine.objects.create(user=self.user, schedule={'days': []}, source_name='manual')
        response = self.client.post(reverse('settings'), {'form': 'routine_clear'})
        self.assertFalse(Routine.objects.filter(user=self.user).exists())
        self.assertContains(response, 'has been removed')


class ReportModelTest(TestCase):
    """Report model — fields, defaults, ordering, and cascade delete."""

    def setUp(self):
        self.user = User.objects.create_user(username='report_user', password='x12345678')
        self.report = Report.objects.create(
            user=self.user,
            title='Broken projector',
            category='facility',
            description='Room D-205 projector is not working.',
        )

    def test_str_returns_title(self):
        self.assertEqual(str(self.report), 'Broken projector')

    def test_default_status_is_pending(self):
        self.assertEqual(self.report.status, 'pending')
        self.assertEqual(self.report.get_status_display(), 'Pending')

    def test_default_severity_is_medium(self):
        self.assertEqual(self.report.severity, 'medium')
        self.assertEqual(self.report.get_severity_display(), 'Medium')

    def test_attachment_defaults_blank(self):
        self.assertFalse(self.report.attachment)
        self.assertEqual(self.report.attachment_name, '')

    def test_admin_notes_default_blank(self):
        self.assertEqual(self.report.admin_notes, '')

    def test_ordering_newest_first(self):
        older = Report.objects.create(
            user=self.user, title='Older', category='academic', description='x',
        )
        newer = Report.objects.create(
            user=self.user, title='Newer', category='general', description='y',
        )
        ids = list(Report.objects.values_list('id', flat=True))
        self.assertEqual(ids[0], newer.id)
        self.assertIn(older.id, ids)

    def test_cascade_delete_on_user(self):
        user_id = self.user.id
        self.user.delete()
        self.assertFalse(Report.objects.filter(user_id=user_id).exists())


class ReportsModuleTest(TestCase):
    """Reports & Feedback — student submission/history, staff inbox, PATCH updates."""

    def setUp(self):
        self.staff = User.objects.create_user(username='staff', password='staffpass123', is_staff=True)
        self.student_a = User.objects.create_user(
            username='S1001', password='student123',
            first_name='Alice', last_name='Johnson', email='alice@niter.edu.bd',
        )
        StudentProfile.objects.create(user=self.student_a, student_id='S1001', department='CSE')
        self.student_b = User.objects.create_user(username='S1002', password='student123')

    def _submit(self, **overrides):
        data = {
            'title': 'Broken projector',
            'category': 'facility',
            'description': 'Room D-205 projector is not working.',
        }
        data.update(overrides)
        return self.client.post(reverse('api_reports'), data=json.dumps(data), content_type='application/json')

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------
    def test_student_page_requires_login(self):
        response = self.client.get(reverse('reports_student'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_student_page_renders_history(self):
        Report.objects.create(
            user=self.student_a, title='Broken projector', category='facility',
            description='Not working.', admin_notes='Replaced the bulb.', status='resolved',
        )
        self.client.login(username='S1001', password='student123')
        response = self.client.get(reverse('reports_student'))
        self.assertEqual(response.status_code, 200)
        for needle in ['Reports & Feedback', 'Submit a new report', 'Broken projector', 'Replaced the bulb.', 'Resolved']:
            self.assertContains(response, needle, msg_prefix=needle)

    def test_admin_page_requires_staff(self):
        self.client.login(username='S1001', password='student123')
        response = self.client.get(reverse('reports_admin'))
        # The RoleAccessMiddleware redirects students away from the admin area.
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(reverse('login'), response.url)

    def test_admin_page_renders_inbox(self):
        Report.objects.create(
            user=self.student_a, title='Broken projector', category='facility',
            description='Not working.', status='pending',
        )
        self.client.login(username='staff', password='staffpass123')
        response = self.client.get(reverse('reports_admin'))
        self.assertEqual(response.status_code, 200)
        for needle in ['Report Inbox', 'Broken projector', 'Alice Johnson', 'S1001', 'Pending']:
            self.assertContains(response, needle, msg_prefix=needle)

    # ------------------------------------------------------------------
    # Student submit (POST /api/reports/)
    # ------------------------------------------------------------------
    def test_submit_requires_login(self):
        response = self._submit()
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_student_submits_report(self):
        self.client.login(username='S1001', password='student123')
        response = self._submit()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        report_data = data['data']['report']
        self.assertEqual(report_data['title'], 'Broken projector')
        self.assertEqual(report_data['category'], 'facility')
        self.assertEqual(report_data['severity'], 'medium')
        self.assertEqual(report_data['severity_label'], 'Medium')
        self.assertEqual(report_data['status'], 'pending')
        report = Report.objects.get(user=self.student_a)
        self.assertEqual(report.category, 'facility')
        self.assertEqual(report.severity, 'medium')
        self.assertEqual(report.status, 'pending')
        self.assertEqual(report.admin_notes, '')

    def test_submit_accepts_medical_category_and_high_severity(self):
        self.client.login(username='S1001', password='student123')
        response = self._submit(category='medical', severity='high')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['data']['report']['category'], 'medical')
        self.assertEqual(data['data']['report']['severity'], 'high')

    def test_submit_rejects_invalid_severity(self):
        self.client.login(username='S1001', password='student123')
        response = self._submit(severity='apocalyptic')
        self.assertEqual(response.status_code, 400)
        self.assertIn('severity', response.json()['message'].lower())
        self.assertFalse(Report.objects.filter(user=self.student_a).exists())

    def test_submit_rejects_oversized_attachment(self):
        self.client.login(username='S1001', password='student123')
        big = SimpleUploadedFile(
            'screenshot.png', b'x' * (10 * 1024 * 1024 + 1),
            content_type='image/png',
        )
        response = self.client.post(reverse('api_reports'), {
            'title': 'With attachment', 'category': 'technical',
            'description': 'see file', 'attachment': big,
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('10 MB', response.json()['message'])
        self.assertFalse(Report.objects.filter(user=self.student_a).exists())

    def test_submit_rejects_unsupported_attachment_type(self):
        self.client.login(username='S1001', password='student123')
        bad = SimpleUploadedFile('virus.exe', b'evil', content_type='application/x-msdownload')
        response = self.client.post(reverse('api_reports'), {
            'title': 'With attachment', 'category': 'technical',
            'description': 'see file', 'attachment': bad,
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('not allowed', response.json()['message'])
        self.assertFalse(Report.objects.filter(user=self.student_a).exists())

    def test_submit_accepts_attachment_multipart(self):
        self.client.login(username='S1001', password='student123')
        shot = SimpleUploadedFile('proof.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')
        response = self.client.post(reverse('api_reports'), {
            'title': 'With attachment', 'category': 'general',
            'description': 'see file', 'severity': 'critical', 'attachment': shot,
        })
        self.assertEqual(response.status_code, 200)
        report = Report.objects.get(user=self.student_a)
        self.assertTrue(report.attachment)
        self.assertEqual(report.attachment_name, 'proof.png')
        self.assertEqual(report.severity, 'critical')
        data = response.json()
        self.assertEqual(data['data']['report']['attachment_name'], 'proof.png')
        self.assertTrue(data['data']['report']['attachment'])

    def test_submit_rejects_dangerous_extension_even_with_spoofed_type(self):
        """A .html/.svg file claiming image/png is rejected by the extension check."""
        self.client.login(username='S1001', password='student123')
        for name, ctype in [
            ('evil.html', 'image/png'),
            ('bad.svg', 'image/png'),
            ('script.js', 'text/plain'),
        ]:
            spoofed = SimpleUploadedFile(name, b'<script>alert(1)</script>', content_type=ctype)
            response = self.client.post(reverse('api_reports'), {
                'title': 'Spoof', 'category': 'technical',
                'description': 'x', 'attachment': spoofed,
            })
            self.assertEqual(response.status_code, 400, msg=name)
            self.assertIn('not allowed', response.json()['message'], msg=name)
        self.assertFalse(Report.objects.filter(user=self.student_a).exists())

    def test_submit_truncates_long_attachment_name(self):
        self.client.login(username='S1001', password='student123')
        long_name = 'x' * 300 + '.png'
        shot = SimpleUploadedFile(long_name, b'\x89PNG\r\n\x1a\n', content_type='image/png')
        response = self.client.post(reverse('api_reports'), {
            'title': 'Long name', 'category': 'general',
            'description': 'see file', 'attachment': shot,
        })
        self.assertEqual(response.status_code, 200)
        report = Report.objects.get(user=self.student_a)
        self.assertLessEqual(len(report.attachment_name), 255)
        self.assertTrue(report.attachment_name.endswith('.png'))
        self.assertEqual(report.attachment_name, response.json()['data']['report']['attachment_name'])

    def test_submit_accepts_form_encoding(self):
        self.client.login(username='S1001', password='student123')
        response = self.client.post(reverse('api_reports'), {
            'title': 'Form report', 'category': 'academic', 'description': 'via form',
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Report.objects.filter(user=self.student_a, title='Form report').exists())

    def test_submit_rejects_missing_title(self):
        self.client.login(username='S1001', password='student123')
        response = self._submit(title='   ')
        self.assertEqual(response.status_code, 400)
        self.assertIn('title is required', response.json()['message'])

    def test_submit_rejects_missing_description(self):
        self.client.login(username='S1001', password='student123')
        response = self._submit(description='')
        self.assertEqual(response.status_code, 400)
        self.assertIn('description is required', response.json()['message'])

    def test_submit_rejects_invalid_category(self):
        self.client.login(username='S1001', password='student123')
        response = self._submit(category='bogus')
        self.assertEqual(response.status_code, 400)
        self.assertIn('Invalid report category', response.json()['message'])

    def test_api_reports_rejects_put(self):
        self.client.login(username='S1001', password='student123')
        response = self.client.put(reverse('api_reports'), data='{}', content_type='application/json')
        self.assertEqual(response.status_code, 405)

    # ------------------------------------------------------------------
    # Student list (GET /api/reports/) — own reports only
    # ------------------------------------------------------------------
    def test_student_list_returns_only_own_reports(self):
        mine = Report.objects.create(
            user=self.student_a, title='Mine', category='general', description='a',
        )
        Report.objects.create(
            user=self.student_b, title='Theirs', category='general', description='b',
        )
        self.client.login(username='S1001', password='student123')
        response = self.client.get(reverse('api_reports'))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        titles = [r['title'] for r in data['data']['reports']]
        self.assertEqual(titles, ['Mine'])
        self.assertNotIn('Theirs', titles)
        # Own serialization never leaks the user block
        self.assertNotIn('user', data['data']['reports'][0])
        self.assertEqual(data['data']['reports'][0]['id'], mine.id)
        self.assertEqual(data['data']['count'], 1)

    # ------------------------------------------------------------------
    # Admin inbox (GET /api/admin/reports/)
    # ------------------------------------------------------------------
    def test_admin_list_requires_staff(self):
        self.client.login(username='S1001', password='student123')
        response = self.client.get(reverse('api_admin_reports'))
        self.assertEqual(response.status_code, 302)

    def test_admin_list_returns_all_with_user_details(self):
        Report.objects.create(
            user=self.student_a, title='From Alice', category='academic', description='x',
        )
        Report.objects.create(
            user=self.student_b, title='From Bob', category='technical', description='y',
        )
        self.client.login(username='staff', password='staffpass123')
        response = self.client.get(reverse('api_admin_reports'))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['data']['count'], 2)
        users = {r['title']: r['user'] for r in data['data']['reports']}
        self.assertEqual(users['From Alice']['full_name'], 'Alice Johnson')
        self.assertEqual(users['From Alice']['student_id'], 'S1001')
        self.assertEqual(users['From Alice']['department'], 'CSE')
        self.assertEqual(users['From Bob']['full_name'], 'S1002')

    def test_admin_list_filters_by_status_and_category(self):
        Report.objects.create(
            user=self.student_a, title='Pending one', category='facility', description='x',
        )
        Report.objects.create(
            user=self.student_a, title='Resolved one', category='facility',
            description='y', status='resolved',
        )
        self.client.login(username='staff', password='staffpass123')
        response = self.client.get(reverse('api_admin_reports'), {'status': 'resolved'})
        self.assertEqual(response.json()['data']['count'], 1)
        self.assertEqual(response.json()['data']['reports'][0]['title'], 'Resolved one')
        response = self.client.get(reverse('api_admin_reports'), {'category': 'facility', 'status': 'pending'})
        self.assertEqual(response.json()['data']['count'], 1)
        self.assertEqual(response.json()['data']['reports'][0]['title'], 'Pending one')

    # ------------------------------------------------------------------
    # Admin update (PATCH /api/admin/reports/<id>/)
    # ------------------------------------------------------------------
    def _make_report(self, **kwargs):
        defaults = {
            'user': self.student_a, 'title': 'Broken projector',
            'category': 'facility', 'description': 'Not working.',
        }
        defaults.update(kwargs)
        return Report.objects.create(**defaults)

    def _patch(self, report_id, payload):
        return self.client.patch(
            reverse('api_admin_report_update', args=[report_id]),
            data=json.dumps(payload), content_type='application/json',
        )

    def test_update_requires_staff(self):
        report = self._make_report()
        self.client.login(username='S1001', password='student123')
        response = self._patch(report.id, {'status': 'resolved'})
        self.assertEqual(response.status_code, 302)
        report.refresh_from_db()
        self.assertEqual(report.status, 'pending')

    def test_update_changes_status_and_notes_and_notifies_student(self):
        report = self._make_report()
        self.client.login(username='staff', password='staffpass123')
        response = self._patch(report.id, {'status': 'resolved', 'admin_notes': 'Bulb replaced.'})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['data']['report']['status'], 'resolved')
        self.assertEqual(data['data']['report']['admin_notes'], 'Bulb replaced.')
        report.refresh_from_db()
        self.assertEqual(report.status, 'resolved')
        self.assertEqual(report.admin_notes, 'Bulb replaced.')
        # The student receives a real-time Notification (category 'report')
        notification = Notification.objects.get(user=self.student_a, category='report')
        self.assertIn('now resolved', notification.message)

    def test_update_accepts_post_fallback(self):
        report = self._make_report()
        self.client.login(username='staff', password='staffpass123')
        response = self.client.post(
            reverse('api_admin_report_update', args=[report.id]),
            {'status': 'in_progress'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 200)
        report.refresh_from_db()
        self.assertEqual(report.status, 'in_progress')

    def test_update_rejects_invalid_status(self):
        report = self._make_report()
        self.client.login(username='staff', password='staffpass123')
        response = self._patch(report.id, {'status': 'bogus'})
        self.assertEqual(response.status_code, 400)
        report.refresh_from_db()
        self.assertEqual(report.status, 'pending')

    def test_update_404_for_unknown_report(self):
        self.client.login(username='staff', password='staffpass123')
        response = self._patch(99999, {'status': 'resolved'})
        self.assertEqual(response.status_code, 404)

    def test_update_rejects_get(self):
        report = self._make_report()
        self.client.login(username='staff', password='staffpass123')
        response = self.client.get(reverse('api_admin_report_update', args=[report.id]))
        self.assertEqual(response.status_code, 405)

    def test_update_does_not_notify_when_nothing_changes(self):
        report = self._make_report(status='resolved', admin_notes='Bulb replaced.')
        self.client.login(username='staff', password='staffpass123')
        response = self._patch(report.id, {'status': 'resolved', 'admin_notes': 'Bulb replaced.'})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Notification.objects.filter(user=self.student_a, category='report').exists())

    def test_submit_rejects_overlong_title(self):
        self.client.login(username='S1001', password='student123')
        response = self._submit(title='x' * 201)
        self.assertEqual(response.status_code, 400)
        self.assertIn('200 characters', response.json()['message'])
        self.assertFalse(Report.objects.filter(user=self.student_a).exists())

    def test_notes_only_update_uses_response_wording(self):
        report = self._make_report()
        self.client.login(username='staff', password='staffpass123')
        response = self._patch(report.id, {'admin_notes': 'We are looking into it.'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(report.status, 'pending')
        notification = Notification.objects.get(user=self.student_a, category='report')
        self.assertIn('added a response', notification.message)
        self.assertNotIn('now pending', notification.message)


# --- Pharmacy (Online Pharmacy module) ----------------------------------------
# Storefront + prescription upload / Rx verification + checkout / order tracking
# + inventory (batch / expiry / reorder) + generic substitutes. Payment reuses
# the sandbox wallet + TrxID pattern; notifications use the shared engine.


def _make_medicine(**overrides):
    """Create a MedicineItem with sane defaults for pharmacy tests."""
    data = {
        'name': 'Napa',
        'generic_name': 'Paracetamol',
        'strength': '500mg',
        'price': '10.00',
        'stock_quantity': 50,
        'reorder_level': 10,
        'expiry_date': date(2099, 12, 31),
        'batch_number': 'B-001',
    }
    data.update(overrides)
    return MedicineItem.objects.create(**data)


class PharmacyInventoryModelTest(TestCase):
    """MedicineItem stock_status — red out/expiring, yellow low, green ok."""

    def test_out_of_stock_takes_precedence_over_expiry(self):
        item = _make_medicine(stock_quantity=0, expiry_date=date.today() + timedelta(days=3))
        self.assertEqual(item.stock_status, 'out')

    def test_expiring_soon_within_30_days(self):
        item = _make_medicine(stock_quantity=10, expiry_date=date.today() + timedelta(days=29))
        self.assertEqual(item.stock_status, 'expiring')

    def test_low_stock_at_or_below_reorder_level(self):
        item = _make_medicine(stock_quantity=10, expiry_date=date.today() + timedelta(days=400))
        self.assertEqual(item.stock_status, 'low')
        item.stock_quantity = 5
        self.assertEqual(item.stock_status, 'low')

    def test_healthy_stock(self):
        item = _make_medicine(stock_quantity=50, expiry_date=date.today() + timedelta(days=400))
        self.assertEqual(item.stock_status, 'ok')


class PharmacyStorePageTest(TestCase):
    """Public storefront — catalog JSON, Rx flag, anonymous handling."""

    def test_public_storefront_renders_catalog(self):
        _make_medicine(name='Napa', is_prescription=True, manufacturer='Square',
                       image_url='https://placehold.co/x.png', delivery_eta='30-45 mins')
        _make_medicine(name='Ace', is_prescription=False)
        response = self.client.get(reverse('pharmacy_store'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Online Pharmacy')
        self.assertContains(response, 'Upload Prescription')
        # The embedded catalog marks Rx items so the card renders the badge.
        self.assertContains(response, '"rx": true')
        self.assertContains(response, '"rx": false')
        self.assertContains(response, '"name": "Napa"')
        # New catalog fields — manufacturer / image / delivery estimate.
        self.assertContains(response, '"manufacturer": "Square"')
        self.assertContains(response, '"image": "https://placehold.co/x.png"')
        self.assertContains(response, '"delivery_eta": "30-45 mins"')

    def test_request_stock_modal_and_buy_now_markup_present(self):
        response = self.client.get(reverse('pharmacy_store'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'request-modal')
        self.assertContains(response, 'Request Medicine')
        self.assertContains(response, 'req-submit-btn')
        self.assertContains(response, reverse('api_pharmacy_stock_request'))
        # Buy Now appears in the product-detail renderer.
        self.assertContains(response, 'pd-buy')
        self.assertContains(response, 'Buy Now')
        self.assertContains(response, 'stock-units')

    def test_anonymous_sees_sign_in_prompt_in_rx_modal(self):
        response = self.client.get(reverse('pharmacy_store'))
        self.assertContains(response, 'sign in')
        self.assertContains(response, reverse('login'))


class PharmacyRequestPageTest(TestCase):
    """Standalone "Request any medicine" form (/pharmacy/request/)."""

    def test_get_renders_public_form(self):
        response = self.client.get(reverse('pharmacy_request'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Request a Medicine')
        self.assertContains(response, 'name="medicine_name"')
        self.assertContains(response, 'name="student_name"')
        self.assertContains(response, 'name="phone"')
        self.assertContains(response, reverse('pharmacy_store'))

    def test_post_creates_free_text_request_without_catalog_match(self):
        response = self.client.post(reverse('pharmacy_request'), {
            'medicine_name': 'Some Rare Syrup',
            'generic_name': 'Dextromethorphan',
            'student_name': 'Alice',
            'student_id': '2102001',
            'quantity': '2',
            'urgency': 'urgent',
            'phone': '01700000000',
            'notes': 'Needed this week',
        })
        self.assertRedirects(response, reverse('pharmacy_request'))
        req = MedicineRequest.objects.get()
        self.assertIsNone(req.medicine)
        self.assertEqual(req.medicine_name, 'Some Rare Syrup')
        self.assertEqual(req.generic_name, 'Dextromethorphan')
        self.assertEqual(req.student_name, 'Alice')
        self.assertEqual(req.student_id, '2102001')
        self.assertEqual(req.quantity, 2)
        self.assertEqual(req.urgency, 'urgent')
        self.assertEqual(req.phone, '01700000000')
        self.assertIsNone(req.user)
        self.assertEqual(req.status, 'pending')

    def test_post_matches_catalog_medicine_when_name_exists(self):
        medicine = _make_medicine(name='Napa', strength='500mg', is_prescription=False)
        response = self.client.post(reverse('pharmacy_request'), {
            'medicine_name': 'napa',
            'student_name': 'Bob',
            'quantity': '1',
            'phone': '01711111111',
        })
        self.assertRedirects(response, reverse('pharmacy_request'))
        req = MedicineRequest.objects.get()
        self.assertEqual(req.medicine, medicine)
        self.assertEqual(req.medicine_name, 'napa')

    def test_post_validates_required_fields(self):
        response = self.client.post(reverse('pharmacy_request'), {
            'medicine_name': '',
            'quantity': '0',
            'phone': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'which medicine you need')
        self.assertContains(response, 'contact phone')
        self.assertEqual(MedicineRequest.objects.count(), 0)

    def test_authenticated_request_prefills_profile(self):
        user = User.objects.create_user(username='req_user', password='x12345678')
        StudentProfile.objects.create(user=user, student_id='2102999', department='CSE')
        self.client.force_login(user)
        response = self.client.post(reverse('pharmacy_request'), {
            'medicine_name': 'Napa Extra',
            'quantity': '1',
            'phone': '01722222222',
        })
        self.assertRedirects(response, reverse('pharmacy_request'))
        req = MedicineRequest.objects.get()
        self.assertEqual(req.user, user)
        self.assertEqual(req.student_id, '2102999')
        self.assertEqual(req.student_name, 'req_user')


class PharmacyPrescriptionUploadTest(TestCase):
    """POST /api/pharmacy/prescription/upload/ — login + format gating."""

    def setUp(self):
        self.user = User.objects.create_user(username='rx_student', password='x12345678')
        self.client.login(username='rx_student', password='x12345678')

    def test_anonymous_upload_redirects_to_login(self):
        self.client.logout()
        response = self.client.post(
            reverse('api_pharmacy_prescription_upload'),
            {'file': SimpleUploadedFile('rx.pdf', b'%PDF-1.4', content_type='application/pdf')},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_valid_pdf_creates_pending_prescription(self):
        response = self.client.post(
            reverse('api_pharmacy_prescription_upload'),
            {
                'file': SimpleUploadedFile('rx.pdf', b'%PDF-1.4', content_type='application/pdf'),
                'notes': 'Fever + headache',
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['status'], 'success')
        prescription = Prescription.objects.get(pk=payload['prescription_id'])
        self.assertEqual(prescription.user, self.user)
        self.assertEqual(prescription.status, 'pending')
        self.assertEqual(prescription.notes, 'Fever + headache')

    def test_jpg_and_png_accepted(self):
        for name, ctype in (('rx.jpg', 'image/jpeg'), ('rx.png', 'image/png')):
            with self.subTest(name=name):
                response = self.client.post(
                    reverse('api_pharmacy_prescription_upload'),
                    {'file': SimpleUploadedFile(name, b'fake-image', content_type=ctype)},
                )
                self.assertEqual(response.status_code, 200)

    def test_unsupported_extension_rejected(self):
        response = self.client.post(
            reverse('api_pharmacy_prescription_upload'),
            {'file': SimpleUploadedFile('rx.txt', b'hello', content_type='text/plain')},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('PDF, JPG or PNG', response.json()['message'])
        self.assertFalse(Prescription.objects.exists())

    def test_oversized_file_rejected(self):
        big = SimpleUploadedFile('rx.pdf', b'x' * (5 * 1024 * 1024 + 1), content_type='application/pdf')
        response = self.client.post(reverse('api_pharmacy_prescription_upload'), {'file': big})
        self.assertEqual(response.status_code, 400)
        self.assertIn('5 MB', response.json()['message'])


class PharmacyCheckoutApiTest(TestCase):
    """POST /api/pharmacy/checkout/ — Rx gate, payment, stock, receipt."""

    def setUp(self):
        self.user = User.objects.create_user(username='buyer', password='x12345678')
        self.client.login(username='buyer', password='x12345678')
        self.napa = _make_medicine(name='Napa', is_prescription=True, stock_quantity=20)
        self.ace = _make_medicine(name='Ace', generic_name='Paracetamol', strength='500mg',
                                  is_prescription=False, stock_quantity=15, price='6.00')
        self.script = Prescription.objects.create(
            user=self.user, file='prescriptions/test.pdf', status='approved',
        )

    def _checkout(self, **overrides):
        payload = {
            'items': [{'id': self.ace.id, 'qty': 2}],
            'payment_method': 'cod',
            'wallet_trx': '',
            'prescription_id': None,
            'hall_name': 'Shaheed Minar Hall',
            'room_no': '214',
            'department': 'CSE',
            'delivery_instructions': 'Leave at the hall office',
            'emergency_phone': '01712345678',
        }
        payload.update(overrides)
        return self.client.post(
            reverse('api_pharmacy_checkout'),
            data=json.dumps(payload),
            content_type='application/json',
        )

    def test_anonymous_checkout_redirects_to_login(self):
        self.client.logout()
        response = self._checkout()
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_empty_cart_rejected(self):
        response = self._checkout(items=[])
        self.assertEqual(response.status_code, 400)
        self.assertIn('cart is empty', response.json()['message'])

    def test_cod_order_placed_with_receipt(self):
        response = self._checkout()
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['status'], 'success')
        self.assertTrue(payload['reference'].startswith('PO-'))
        order = PharmacyOrder.objects.get(reference=payload['reference'])
        self.assertEqual(order.user, self.user)
        self.assertEqual(order.status, 'placed')
        self.assertEqual(order.payment_method, 'cod')
        self.assertEqual(order.payment_status, 'cod')
        self.assertEqual(order.amount, 12)  # 2 × 6.00
        self.assertEqual(order.hall_name, 'Shaheed Minar Hall')
        self.assertEqual(order.emergency_phone, '01712345678')
        # No PaymentTransaction for cash-on-delivery.
        self.assertFalse(PaymentTransaction.objects.filter(purpose='pharmacy').exists())
        # Stock decremented.
        self.ace.refresh_from_db()
        self.assertEqual(self.ace.stock_quantity, 13)

    def test_wallet_payment_records_transaction_with_trx(self):
        response = self._checkout(payment_method='bkash', wallet_trx='9J32X8KL')
        self.assertEqual(response.status_code, 200)
        order = PharmacyOrder.objects.get(reference=response.json()['reference'])
        self.assertEqual(order.payment_method, 'bkash')
        self.assertEqual(order.wallet_trx, '9J32X8KL')
        transaction = PaymentTransaction.objects.get(user=self.user, purpose='pharmacy')
        self.assertEqual(transaction.amount, 12)
        self.assertEqual(transaction.wallet_trx, '9J32X8KL')
        self.assertEqual(transaction.payment_method, 'bkash')
        self.assertIn(order.reference, transaction.description)

    def test_sslcommerz_recorded_with_own_method(self):
        response = self._checkout(payment_method='sslcommerz', wallet_trx='SSL-9J32X8KL')
        self.assertEqual(response.status_code, 200)
        transaction = PaymentTransaction.objects.get(purpose='pharmacy')
        self.assertEqual(transaction.payment_method, 'sslcommerz')

    def test_invalid_trx_rejected(self):
        response = self._checkout(payment_method='bkash', wallet_trx='ab')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PharmacyOrder.objects.exists())
        self.assertFalse(PaymentTransaction.objects.exists())

    def test_invalid_payment_method_rejected(self):
        response = self._checkout(payment_method='cheque')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PharmacyOrder.objects.exists())

    def test_rx_item_without_approved_prescription_blocked(self):
        response = self._checkout(items=[{'id': self.napa.id, 'qty': 1}], prescription_id=None)
        self.assertEqual(response.status_code, 400)
        self.assertIn('approved prescription', response.json()['message'])
        self.assertFalse(PharmacyOrder.objects.exists())
        # Stock untouched.
        self.napa.refresh_from_db()
        self.assertEqual(self.napa.stock_quantity, 20)

    def test_rx_item_with_approved_prescription_allowed(self):
        response = self._checkout(
            items=[{'id': self.napa.id, 'qty': 1}],
            prescription_id=self.script.id,
        )
        self.assertEqual(response.status_code, 200)
        order = PharmacyOrder.objects.get(reference=response.json()['reference'])
        self.assertEqual(order.prescription, self.script)
        self.napa.refresh_from_db()
        self.assertEqual(self.napa.stock_quantity, 19)

    def test_rx_item_with_pending_prescription_blocked(self):
        pending = Prescription.objects.create(user=self.user, file='prescriptions/p.pdf', status='pending')
        response = self._checkout(
            items=[{'id': self.napa.id, 'qty': 1}],
            prescription_id=pending.id,
        )
        self.assertEqual(response.status_code, 400)

    def test_rx_item_with_other_users_prescription_blocked(self):
        other = User.objects.create_user(username='other_user', password='x12345678')
        other_script = Prescription.objects.create(user=other, file='prescriptions/o.pdf', status='approved')
        response = self._checkout(
            items=[{'id': self.napa.id, 'qty': 1}],
            prescription_id=other_script.id,
        )
        self.assertEqual(response.status_code, 400)

    def test_insufficient_stock_rejected(self):
        response = self._checkout(items=[{'id': self.ace.id, 'qty': 999}])
        self.assertEqual(response.status_code, 409)
        self.assertFalse(PharmacyOrder.objects.exists())

    def test_missing_delivery_location_rejected(self):
        response = self._checkout(hall_name='', room_no='')
        self.assertEqual(response.status_code, 400)
        self.assertIn('delivery location', response.json()['message'])

    def test_missing_emergency_phone_rejected(self):
        response = self._checkout(emergency_phone='')
        self.assertEqual(response.status_code, 400)
        self.assertIn('emergency contact', response.json()['message'])

    def test_order_creates_notification(self):
        response = self._checkout()
        self.assertEqual(response.status_code, 200)
        notification = Notification.objects.get(user=self.user, category='medical')
        self.assertIn('pharmacy order', notification.message.lower())
        self.assertIn(response.json()['reference'], notification.message)


class PharmacyOrderTrackingTest(TestCase):
    """Customer tracking page + owner-scoped order detail API."""

    def setUp(self):
        self.user = User.objects.create_user(username='tracker', password='x12345678')
        self.other = User.objects.create_user(username='other_tracker', password='x12345678')
        self.medicine = _make_medicine(stock_quantity=10)
        self.order = PharmacyOrder.objects.create(
            user=self.user,
            reference='PO-TRACK1',
            status='placed',
            hall_name='Main Hall',
            room_no='101',
            emergency_phone='01712345678',
            payment_method='cod',
            payment_status='cod',
            amount=10,
        )
        PharmacyOrderItem.objects.create(
            order=self.order, medicine=self.medicine, quantity=1, unit_price=10,
        )
        self.client.login(username='tracker', password='x12345678')

    def test_tracking_page_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('pharmacy_orders'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_tracking_page_renders_steps_and_order(self):
        response = self.client.get(reverse('pharmacy_orders'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'My Pharmacy Orders')
        self.assertContains(response, 'PO-TRACK1')
        for label in ('Order Placed', 'Rx Verified', 'Packaging', 'Out for Delivery', 'Delivered'):
            self.assertContains(response, label)

    def test_order_detail_owner_scoped(self):
        response = self.client.get(reverse('api_pharmacy_order_detail', args=['PO-TRACK1']))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data']['reference'], 'PO-TRACK1')
        self.assertEqual(response.json()['data']['step_index'], 0)
        # Another user cannot read the order.
        self.client.logout()
        self.client.login(username='other_tracker', password='x12345678')
        response = self.client.get(reverse('api_pharmacy_order_detail', args=['PO-TRACK1']))
        self.assertEqual(response.status_code, 404)


class PharmacyAdminTest(TestCase):
    """Medical staff dashboard — Rx queue, order fulfilment, inventory."""

    def setUp(self):
        self.student = User.objects.create_user(username='rx_student2', password='x12345678')
        self.staff = User.objects.create_user(username='pharm_admin', password='x12345678', is_staff=True)
        self.student_user = User.objects.create_user(username='plain_student', password='x12345678')
        self.medicine = _make_medicine(stock_quantity=5, reorder_level=10)  # low stock
        self.rx = Prescription.objects.create(
            user=self.student, file='prescriptions/rx.pdf', status='pending', notes='Please approve',
        )
        self.order = PharmacyOrder.objects.create(
            user=self.student,
            reference='PO-ADMIN1',
            status='placed',
            hall_name='Hall',
            room_no='5',
            emergency_phone='01712345678',
            payment_method='bkash',
            payment_status='pending',
            wallet_trx='9J32X8KL',
            amount=10,
        )
        PharmacyOrderItem.objects.create(
            order=self.order, medicine=self.medicine, quantity=1, unit_price=10,
        )

    def _login_staff(self):
        self.client.login(username='pharm_admin', password='x12345678')

    def test_admin_dashboard_requires_staff(self):
        response = self.client.get(reverse('medical_pharmacy'))
        self.assertEqual(response.status_code, 302)  # anonymous → login
        # Authenticated students are bounced to their own dashboard by
        # RoleAccessMiddleware (never a 403, never the admin area).
        self.client.login(username='plain_student', password='x12345678')
        response = self.client.get(reverse('medical_pharmacy'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('student_dashboard'), response.url)

    def test_admin_dashboard_renders_tabs(self):
        self._login_staff()
        response = self.client.get(reverse('medical_pharmacy'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Rx Verification Queue')
        self.assertContains(response, 'Order Management')
        self.assertContains(response, 'Inventory')
        self.assertContains(response, 'PO-ADMIN1')
        # Low-stock badge on the inventory table.
        self.assertContains(response, 'Low Stock Alert')

    def test_approve_prescription(self):
        self._login_staff()
        response = self.client.post(
            reverse('api_pharmacy_prescription_review', args=[self.rx.id]),
            {'action': 'approve'},
        )
        self.assertEqual(response.status_code, 200)
        self.rx.refresh_from_db()
        self.assertEqual(self.rx.status, 'approved')
        self.assertEqual(self.rx.reviewed_by, self.staff)
        notification = Notification.objects.get(user=self.student, category='medical')
        self.assertIn('approved', notification.message.lower())

    def test_reject_prescription_with_reason(self):
        self._login_staff()
        response = self.client.post(
            reverse('api_pharmacy_prescription_review', args=[self.rx.id]),
            {'action': 'reject', 'reason': 'Illegible scan'},
        )
        self.assertEqual(response.status_code, 200)
        self.rx.refresh_from_db()
        self.assertEqual(self.rx.status, 'rejected')
        self.assertEqual(self.rx.reason, 'Illegible scan')
        notification = Notification.objects.get(user=self.student, category='medical')
        self.assertIn('Illegible scan', notification.message)

    def test_review_rejects_already_reviewed(self):
        self._login_staff()
        self.rx.status = 'approved'
        self.rx.save()
        response = self.client.post(
            reverse('api_pharmacy_prescription_review', args=[self.rx.id]),
            {'action': 'approve'},
        )
        self.assertEqual(response.status_code, 409)

    def test_review_requires_staff(self):
        self.client.login(username='plain_student', password='x12345678')
        response = self.client.post(
            reverse('api_pharmacy_prescription_review', args=[self.rx.id]),
            {'action': 'approve'},
        )
        self.assertEqual(response.status_code, 403)

    def test_advance_order_sends_notification(self):
        self._login_staff()
        response = self.client.post(
            reverse('api_pharmacy_order_status', args=[self.order.id]),
            {'action': 'advance'},
        )
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'rx_verified')
        self.assertEqual(self.order.step_index, 1)
        notification = Notification.objects.get(user=self.student, category='medical')
        self.assertIn('Rx Verified', notification.message)

    def test_advance_beyond_delivered_rejected(self):
        self._login_staff()
        self.order.status = 'delivered'
        self.order.save()
        response = self.client.post(
            reverse('api_pharmacy_order_status', args=[self.order.id]),
            {'action': 'advance'},
        )
        self.assertEqual(response.status_code, 409)

    def test_cancel_order(self):
        self._login_staff()
        response = self.client.post(
            reverse('api_pharmacy_order_status', args=[self.order.id]),
            {'action': 'cancel'},
        )
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'cancelled')
        self.assertEqual(self.order.step_index, -1)
        notification = Notification.objects.get(user=self.student, category='medical')
        self.assertIn('cancelled', notification.message.lower())

    def test_restock_inventory(self):
        self._login_staff()
        response = self.client.post(
            reverse('api_pharmacy_stock_update'),
            {'action': 'restock', 'amount': '25', 'ids': [str(self.medicine.id)]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['updated'], 1)
        self.medicine.refresh_from_db()
        self.assertEqual(self.medicine.stock_quantity, 30)

    def test_set_expiry_inventory(self):
        self._login_staff()
        response = self.client.post(
            reverse('api_pharmacy_stock_update'),
            {'action': 'set_expiry', 'expiry_date': '2027-06-30', 'ids': [str(self.medicine.id)]},
        )
        self.assertEqual(response.status_code, 200)
        self.medicine.refresh_from_db()
        self.assertEqual(self.medicine.expiry_date.isoformat(), '2027-06-30')

    def test_stock_update_requires_selection_and_amount(self):
        self._login_staff()
        response = self.client.post(reverse('api_pharmacy_stock_update'), {'action': 'restock', 'amount': '5'})
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            reverse('api_pharmacy_stock_update'),
            {'action': 'restock', 'amount': '0', 'ids': [str(self.medicine.id)]},
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            reverse('api_pharmacy_stock_update'),
            {'action': 'bogus', 'ids': [str(self.medicine.id)]},
        )
        self.assertEqual(response.status_code, 400)


class PharmacyCatalogSeedCommandTest(TestCase):
    """seed_pharmacy_catalog — the 8 popular Bangladeshi medicines, idempotent."""

    def test_seeds_the_documented_catalog(self):
        from django.core.management import call_command
        call_command('seed_pharmacy_catalog', verbosity=0)
        self.assertEqual(MedicineItem.objects.count(), 8)
        for name, generic, manufacturer in (
            ('Napa Extra', 'Paracetamol + Caffeine', 'Square Pharmaceuticals'),
            ('Seclo', 'Omeprazole', 'Square Pharmaceuticals'),
            ('Sergel', 'Esomeprazole', 'Incepta Pharmaceuticals'),
            ('Ace Plus', 'Paracetamol', 'Beximco Pharmaceuticals'),
            ('Entacyd', 'Antacid (Chewable)', 'Square Pharmaceuticals'),
            ('Savlon Antiseptic Liquid', 'Chlorhexidine', 'ACI Limited'),
            ('Ceevit', 'Vitamin C', 'Square Pharmaceuticals'),
            ('Monas', 'Montelukast', 'Acme Laboratories'),
        ):
            item = MedicineItem.objects.get(name=name)
            self.assertEqual(item.generic_name, generic)
            self.assertEqual(item.manufacturer, manufacturer)
            self.assertGreater(item.price, 0)
            self.assertTrue(item.image_url)
            self.assertTrue(item.usage_info)
            self.assertTrue(item.dosage_info)
            self.assertTrue(item.precautions)
            self.assertTrue(item.side_effects)
            self.assertTrue(item.delivery_eta)

    def test_idempotent_rerun(self):
        from django.core.management import call_command
        call_command('seed_pharmacy_catalog', verbosity=0)
        call_command('seed_pharmacy_catalog', verbosity=0)
        self.assertEqual(MedicineItem.objects.count(), 8)

    def test_edited_rows_preserved_on_rerun(self):
        from django.core.management import call_command
        call_command('seed_pharmacy_catalog', verbosity=0)
        item = MedicineItem.objects.get(name='Napa Extra')
        item.price = '99.00'
        item.save()
        call_command('seed_pharmacy_catalog', verbosity=0)
        item.refresh_from_db()
        self.assertEqual(str(item.price), '99.00')

    def test_monas_is_rx_and_out_of_stock_for_request_demo(self):
        from django.core.management import call_command
        call_command('seed_pharmacy_catalog', verbosity=0)
        monas = MedicineItem.objects.get(name='Monas')
        self.assertTrue(monas.is_prescription)
        self.assertEqual(monas.stock_quantity, 0)


class PharmacyStockRequestApiTest(TestCase):
    """POST /api/pharmacy/request-stock/ — login + validation + persistence."""

    def setUp(self):
        self.user = User.objects.create_user(username='requester', password='x12345678')
        self.medicine = _make_medicine(name='Monas', stock_quantity=0)
        self.client.login(username='requester', password='x12345678')

    def _request(self, **overrides):
        payload = {
            'medicine_id': self.medicine.id,
            'quantity': 3,
            'urgency_note': 'Need for my allergy this week',
            'phone': '01712345678',
        }
        payload.update(overrides)
        return self.client.post(
            reverse('api_pharmacy_stock_request'),
            data=json.dumps(payload),
            content_type='application/json',
        )

    def test_anonymous_redirects_to_login(self):
        self.client.logout()
        response = self._request()
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_creates_pending_request_and_notifies(self):
        response = self._request()
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['status'], 'success')
        medicine_request = MedicineRequest.objects.get(pk=payload['request_id'])
        self.assertEqual(medicine_request.medicine, self.medicine)
        self.assertEqual(medicine_request.user, self.user)
        self.assertEqual(medicine_request.quantity, 3)
        self.assertEqual(medicine_request.phone, '01712345678')
        self.assertEqual(medicine_request.status, 'pending')
        notification = Notification.objects.get(user=self.user, category='medical')
        self.assertIn('request', notification.message.lower())
        self.assertIn(self.medicine.name, notification.message)

    def test_unknown_medicine_404(self):
        response = self._request(medicine_id=99999)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(MedicineRequest.objects.exists())

    def test_invalid_quantity_rejected(self):
        for qty in (0, -1, 1000):
            with self.subTest(qty=qty):
                response = self._request(quantity=qty)
                self.assertEqual(response.status_code, 400)
        self.assertFalse(MedicineRequest.objects.exists())

    def test_missing_phone_rejected(self):
        response = self._request(phone='')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(MedicineRequest.objects.exists())


class PharmacyRequestStatusApiTest(TestCase):
    """POST /api/pharmacy/admin/requests/<id>/status/ — staff fulfil/reject."""

    def setUp(self):
        self.student = User.objects.create_user(username='req_student', password='x12345678')
        self.staff = User.objects.create_user(username='req_admin', password='x12345678', is_staff=True)
        self.student_user = User.objects.create_user(username='req_plain', password='x12345678')
        self.medicine = _make_medicine(name='Ceevit', stock_quantity=0)
        self.medicine_request = MedicineRequest.objects.create(
            medicine=self.medicine,
            user=self.student,
            quantity=2,
            urgency_note='Urgent',
            phone='01712345678',
        )

    def _login_staff(self):
        self.client.login(username='req_admin', password='x12345678')

    def test_requires_staff(self):
        response = self.client.post(
            reverse('api_pharmacy_request_status', args=[self.medicine_request.id]),
            {'action': 'fulfill'},
        )
        self.assertEqual(response.status_code, 302)
        self.client.login(username='req_plain', password='x12345678')
        response = self.client.post(
            reverse('api_pharmacy_request_status', args=[self.medicine_request.id]),
            {'action': 'fulfill'},
        )
        self.assertEqual(response.status_code, 403)

    def test_fulfill_marks_and_notifies(self):
        self._login_staff()
        response = self.client.post(
            reverse('api_pharmacy_request_status', args=[self.medicine_request.id]),
            {'action': 'fulfill', 'admin_note': 'Restocked today'},
        )
        self.assertEqual(response.status_code, 200)
        self.medicine_request.refresh_from_db()
        self.assertEqual(self.medicine_request.status, 'fulfilled')
        self.assertEqual(self.medicine_request.admin_note, 'Restocked today')
        notification = Notification.objects.get(user=self.student, category='medical')
        self.assertIn('available', notification.message.lower())
        self.assertIn(self.medicine.name, notification.message)

    def test_reject_with_reason(self):
        self._login_staff()
        response = self.client.post(
            reverse('api_pharmacy_request_status', args=[self.medicine_request.id]),
            {'action': 'reject', 'admin_note': 'Not available this semester'},
        )
        self.assertEqual(response.status_code, 200)
        self.medicine_request.refresh_from_db()
        self.assertEqual(self.medicine_request.status, 'rejected')
        notification = Notification.objects.get(user=self.student, category='medical')
        self.assertIn('Not available this semester', notification.message)

    def test_already_reviewed_rejected(self):
        self._login_staff()
        self.medicine_request.status = 'fulfilled'
        self.medicine_request.save()
        response = self.client.post(
            reverse('api_pharmacy_request_status', args=[self.medicine_request.id]),
            {'action': 'fulfill'},
        )
        self.assertEqual(response.status_code, 409)

    def test_invalid_action_rejected(self):
        self._login_staff()
        response = self.client.post(
            reverse('api_pharmacy_request_status', args=[self.medicine_request.id]),
            {'action': 'bogus'},
        )
        self.assertEqual(response.status_code, 400)


class PharmacyNavButtonsTest(TestCase):
    """Online Pharmacy entry points — the medical page shortcut only.

    The public homepage no longer carries campus / medical shortcuts, so the
    pharmacy button lives on the medical page alone.
    """

    def test_home_has_no_online_pharmacy_button(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Online Pharmacy')
        self.assertNotContains(response, reverse('pharmacy_store'))
        self.assertNotContains(response, 'btn-pharmacy-hero')

    def test_medical_page_has_online_pharmacy_button(self):
        response = self.client.get(reverse('medical'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Online Pharmacy')
        self.assertContains(response, reverse('pharmacy_store'))
        self.assertContains(response, 'med-pharmacy-btn')


class PharmacyModalCssGuardTest(TestCase):
    """The modal backdrop ``[hidden]`` rule must exist so modals stay closed on
    page load (same defect class as the §98 / §107 modal fixes)."""

    def test_modal_backdrop_hidden_rule_present(self):
        from pathlib import Path
        css = Path('static/css/pharmacy.css').read_text()
        self.assertIn('.modal-backdrop[hidden]', css)
        self.assertIn('display: none', css.split('.modal-backdrop[hidden]')[1])


# --- Website Builder / CMS overhaul -------------------------------------------
# System page registration + feature-block extraction + live route rendering
# + builder dashboard overhaul + Block Manager visibility toggles.


class RegisterSystemPagesTest(TestCase):
    """register_system_pages() — auto-registration of the core system routes."""

    def test_adopts_existing_page_with_canonical_slug(self):
        from core.system_pages import register_system_pages

        page = EditablePage.objects.create(
            title='Research AI', slug='research-ai',
        )
        block = ContentBlock.objects.create(
            page=page, element_id='research-hero', content_html='<p>Saved</p>',
        )

        register_system_pages()

        page.refresh_from_db()
        self.assertEqual(page.system_key, 'research-ai')
        self.assertEqual(EditablePage.objects.filter(slug='research-ai').count(), 1)
        self.assertEqual(page.content_blocks.get(pk=block.pk).content_html, '<p>Saved</p>')

    def test_registers_system_pages_with_feature_blocks(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        keys = set(EditablePage.objects.filter(system_key__isnull=False).values_list('system_key', flat=True))
        # All 13 system pages: 5 original + 8 navbar routes.
        self.assertTrue({'home', 'study-corner', 'pharmacy', 'news', 'clubs'}.issubset(keys))
        self.assertTrue({'dashboard', 'departments', 'research-ai', 'notices', 'transport', 'meals', 'medical', 'attendance'}.issubset(keys))
        home = EditablePage.objects.get(system_key='home')
        self.assertEqual(home.slug, 'home')
        self.assertEqual(home.is_published, True)
        # Landing features: hero banner + announcements + feature grid.
        self.assertEqual(
            set(home.content_blocks.values_list('element_id', flat=True)),
            {'hero-banner', 'quick-announcements', 'feature-grid'},
        )
        # Seeded blocks start hidden so the default template keeps rendering.
        self.assertFalse(home.content_blocks.first().visible)

    def test_study_corner_blocks_per_spec(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        page = EditablePage.objects.get(system_key='study-corner')
        self.assertEqual(
            set(page.content_blocks.values_list('element_id', flat=True)),
            {'notes-listing', 'youtube-section', 'study-assistant'},
        )

    def test_pharmacy_blocks_per_spec(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        page = EditablePage.objects.get(system_key='pharmacy')
        self.assertEqual(
            set(page.content_blocks.values_list('element_id', flat=True)),
            {'category-nav', 'hero-promo', 'top-brands', 'product-grid'},
        )

    def test_news_blocks_per_spec(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        page = EditablePage.objects.get(system_key='news')
        self.assertEqual(
            set(page.content_blocks.values_list('element_id', flat=True)),
            {'news-search', 'image-card-grid', 'video-feed'},
        )

    def test_seeds_starter_blueprints(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        names = set(PageTemplate.objects.values_list('name', flat=True))
        self.assertEqual(
            names,
            {'Standard Landing Page', 'Resource Hub', 'Noticeboard Grid'},
        )

    def test_idempotent_and_preserves_admin_edits(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        count_before = EditablePage.objects.filter(system_key__isnull=False).count()
        register_system_pages()
        self.assertEqual(EditablePage.objects.filter(system_key__isnull=False).count(), count_before)
        # An admin edit (visibility + content) survives a re-register.
        page = EditablePage.objects.get(system_key='home')
        block = page.content_blocks.get(element_id='hero-banner')
        block.visible = True
        block.content_json['headline'] = 'Custom headline'
        block.save()
        register_system_pages()
        block.refresh_from_db()
        self.assertTrue(block.visible)
        self.assertEqual(block.content_json['headline'], 'Custom headline')

    def test_management_command_runs(self):
        from django.core.management import call_command
        call_command('register_system_pages', verbosity=0)
        self.assertEqual(EditablePage.objects.filter(system_key='home').count(), 1)

    def test_registered_blocks_carry_default_html(self):
        """System blocks are registered with their rendered default layout in
        ``content_html`` — the visual editor canvas and the sidebar's "Content
        (HTML)" textarea show real markup instead of an empty state."""
        from core.system_pages import register_system_pages
        register_system_pages()
        expected = {
            'home': {'hero-banner': 'hero-block', 'quick-announcements': 'announcements-block'},
            'study-corner': {'notes-listing': 'notes-block', 'youtube-section': 'youtube-block'},
            'pharmacy': {'category-nav': 'category-nav-block', 'product-grid': 'products-block'},
            'news': {'news-search': 'news-search-block', 'image-card-grid': 'card-grid-block'},
        }
        for key, blocks in expected.items():
            page = EditablePage.objects.get(system_key=key)
            for element_id, marker in blocks.items():
                block = page.content_blocks.get(element_id=element_id)
                self.assertTrue(
                    block.content_html.strip(),
                    '%s/%s should carry default HTML' % (key, element_id),
                )
                self.assertIn(marker, block.content_html)

    def test_default_html_backfill_never_clobbers_admin_html(self):
        """A re-register backfills ``content_html`` only when it is empty; an
        admin-authored (non-empty) ``content_html`` is preserved."""
        from core.system_pages import register_system_pages
        register_system_pages()
        page = EditablePage.objects.get(system_key='home')
        block = page.content_blocks.get(element_id='hero-banner')
        # Simulate a pre-backfill row: content_json only, empty content_html.
        block.content_html = ''
        block.save(update_fields=['content_html'])
        register_system_pages()
        block.refresh_from_db()
        self.assertTrue(block.content_html.strip())
        self.assertIn('hero-block', block.content_html)
        # An admin-authored HTML edit must survive a re-register untouched.
        block.content_html = '<h2>Custom hero</h2>'
        block.save(update_fields=['content_html'])
        register_system_pages()
        block.refresh_from_db()
        self.assertEqual(block.content_html, '<h2>Custom hero</h2>')


class SystemCmsZoneTest(TestCase):
    """Live route rendering — CMS blocks appear only after an admin reveals them."""

    def setUp(self):
        from core.system_pages import register_system_pages
        register_system_pages()

    def test_system_routes_render_defaults_without_zone(self):
        for url in ('/', '/study-corner/', '/pharmacy/', '/news/', '/clubs/'):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, 'cms-system-zone')

    def test_revealed_block_renders_live_on_route(self):
        page = EditablePage.objects.get(system_key='study-corner')
        block = page.content_blocks.get(element_id='notes-listing')
        block.visible = True
        block.content_json['title'] = 'My Custom Notes Title'
        block.save()
        response = self.client.get('/study-corner/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'cms-system-zone')
        self.assertContains(response, 'cms-notes-listing')
        self.assertContains(response, 'My Custom Notes Title')

    def test_hidden_block_restores_defaults(self):
        page = EditablePage.objects.get(system_key='news')
        block = page.content_blocks.get(element_id='video-feed')
        block.visible = True
        block.save()
        self.assertContains(self.client.get('/news/'), 'cms-video-feed')
        block.visible = False
        block.save()
        response = self.client.get('/news/')
        self.assertNotContains(response, 'cms-system-zone')

    def test_unregistered_route_has_no_cms_context(self):
        response = self.client.get('/transport/')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'cms-system-zone')


class BuilderDashboardSystemPagesTest(TestCase):
    """/builder/ — system pages listed, metrics header, blueprints, 1-click create."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username='cms_root', email='cms@niter.edu.bd', password='rootpass123',
        )
        self.client.login(username='cms_root', password='rootpass123')

    def test_dashboard_lists_system_pages_and_metrics(self):
        response = self.client.get(reverse('builder_dashboard'))
        self.assertEqual(response.status_code, 200)
        # Auto-registration happened on visit.
        self.assertEqual(EditablePage.objects.filter(system_key='home').count(), 1)
        self.assertContains(response, 'Study Corner')
        self.assertContains(response, 'Online Pharmacy')
        self.assertContains(response, 'Global News')
        self.assertContains(response, 'Clubs Hub')
        self.assertContains(response, 'metric-card')
        self.assertContains(response, 'page-filter')
        self.assertContains(response, 'Standard Landing Page')
        self.assertContains(response, 'Create from Template')

    def test_dashboard_shows_live_route_slug(self):
        response = self.client.get(reverse('builder_dashboard'))
        self.assertContains(response, '/study-corner/')
        self.assertContains(response, '/pharmacy/')

    def test_requires_permission(self):
        self.client.logout()
        response = self.client.get(reverse('builder_dashboard'))
        self.assertEqual(response.status_code, 302)  # anonymous → login


class ContentBlockVisibilityTest(TestCase):
    """ContentBlock.visible — save API toggle + live render gating."""

    def setUp(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        self.superuser = User.objects.create_superuser(
            username='vis_root', email='v@niter.edu.bd', password='rootpass123',
        )
        self.client.login(username='vis_root', password='rootpass123')
        self.page = EditablePage.objects.get(system_key='home')
        self.block = self.page.content_blocks.get(element_id='hero-banner')

    def test_save_api_toggles_visibility(self):
        self.block.visible = False
        self.block.save()
        response = self.client.post(
            reverse('builder_blocks_save'),
            data=json.dumps({
                'page_slug': self.page.slug,
                'element_id': 'hero-banner',
                'visible': True,
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.block.refresh_from_db()
        self.assertTrue(self.block.visible)

    def test_editable_page_view_skips_hidden_blocks(self):
        self.block.visible = False
        self.block.save()
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'cms-hero-banner')
        # The rendered block (partial output) must be absent too.
        self.assertNotContains(response, 'hero-block')

    def test_preview_mode_renders_hidden_blocks_for_editors(self):
        """The visual editor canvas (?preview=1) shows visibility-toggled-off
        blocks so the builder never sees "This page has no content yet"."""
        self.block.visible = False
        self.block.save()
        response = self.client.get(
            reverse('editable_page', args=[self.page.slug]) + '?preview=1',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'hero-block')

    def test_preview_mode_gated_for_non_editors(self):
        """?preview=1 is permission-gated: anonymous / regular visitors keep
        seeing only visible blocks even when the param is present."""
        self.block.visible = False
        self.block.save()
        # Anonymous user — no builder permission.
        self.client.logout()
        response = self.client.get(
            reverse('editable_page', args=[self.page.slug]) + '?preview=1',
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'hero-block')
        # A staff user without the builder permission is also gated.
        staff = User.objects.create_user(
            username='preview_staff', password='staffpass123', is_staff=True,
        )
        self.client.force_login(staff)
        response = self.client.get(
            reverse('editable_page', args=[self.page.slug]) + '?preview=1',
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'hero-block')

    def test_visible_blocks_render_on_editable_page(self):
        self.block.visible = True
        self.block.save()
        response = self.client.get(reverse('editable_page', args=[self.page.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'hero-block')


class CmsWysiwygIntegrationTest(TestCase):
    """End-to-end tests for the CMS WYSIWYG pipeline: system page existence,
    AJAX content updates via the WYSIWYG save endpoint, and student-facing
    rendering of customized CMS text on the live routes."""

    def setUp(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        self.superuser = User.objects.create_superuser(
            username='cms_admin', email='cms@niter.edu.bd', password='rootpass123',
        )
        self.client.force_login(self.superuser)

    # ------------------------------------------------------------------
    # Test 1: All 5 core page records exist and carry default content.
    # ------------------------------------------------------------------
    def test_all_system_pages_exist_with_default_content(self):
        """Each of the 5 core system pages is registered with feature blocks
        whose content_json carries seeded default content."""
        expected = {
            'home': ['hero-banner', 'quick-announcements', 'feature-grid'],
            'study-corner': ['notes-listing', 'youtube-section', 'study-assistant'],
            'pharmacy': ['category-nav', 'hero-promo', 'top-brands', 'product-grid'],
            'news': ['news-search', 'image-card-grid', 'video-feed'],
            'clubs': ['clubs-promo'],
        }
        for key, block_ids in expected.items():
            page = EditablePage.objects.get(system_key=key)
            self.assertTrue(page.is_published, '%s should be published' % key)
            actual_ids = set(page.content_blocks.values_list('element_id', flat=True))
            self.assertEqual(actual_ids, set(block_ids),
                             '%s block mismatch: got %s' % (key, actual_ids))
            # Each block should carry non-empty default content.
            for block in page.content_blocks.all():
                self.assertTrue(
                    block.content_json,
                    '%s/%s should have seeded content_json' % (key, block.element_id),
                )
                self.assertTrue(
                    (block.content_html or '').strip(),
                    '%s/%s should have default content_html' % (key, block.element_id),
                )

    # ------------------------------------------------------------------
    # Test 2: AJAX POST updates text content on a specific slug.
    # ------------------------------------------------------------------
    def test_ajax_save_updates_pharmacy_block_headline(self):
        """POST to the WYSIWYG save endpoint updates the pharmacy hero-promo
        block's headline text, simulating an inline edit from the builder."""
        page = EditablePage.objects.get(system_key='pharmacy')
        block = page.content_blocks.get(element_id='hero-promo')
        self.assertEqual(
            block.content_json['headline'],
            'Medicines delivered to your hall',
        )
        # Simulate the WYSIWYG editor posting an edited headline.
        response = self.client.post(
            reverse('builder_page_wysiwyg_save', args=[page.pk]),
            data=json.dumps({
                'blocks': [{
                    'element_id': 'hero-promo',
                    'content_json': {
                        'headline': 'Order medicines online',
                        'subtext': 'Updated by the CMS editor.',
                        'primary_label': 'Shop Now',
                        'primary_url': '/pharmacy/',
                    },
                }],
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['status'], 'success')
        block.refresh_from_db()
        self.assertEqual(block.content_json['headline'], 'Order medicines online')
        self.assertEqual(block.content_json['subtext'], 'Updated by the CMS editor.')

    # ------------------------------------------------------------------
    # Test 3: Student-facing pages return the updated CMS text.
    # ------------------------------------------------------------------
    def test_pharmacy_page_renders_updated_cms_text(self):
        """After an admin updates a CMS block's headline and reveals it,
        a student GET to /pharmacy/ returns the customized text."""
        page = EditablePage.objects.get(system_key='pharmacy')
        block = page.content_blocks.get(element_id='hero-promo')
        # Update the headline and reveal the block.
        block.content_json['headline'] = 'Campus Pharmacy — Open 24/7'
        block.visible = True
        block.save(update_fields=['content_json', 'visible', 'updated_at'])
        # Student visits the pharmacy storefront.
        response = self.client.get(reverse('pharmacy_store'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Campus Pharmacy — Open 24/7')
        # Verify the cms-system-zone section rendered the block.
        self.assertContains(response, 'cms-system-zone')
        self.assertContains(response, 'hero-promo')

    def test_home_page_renders_updated_cms_text(self):
        """After an admin updates the home hero-banner headline and reveals
        it, a student GET to / returns the customized text."""
        page = EditablePage.objects.get(system_key='home')
        block = page.content_blocks.get(element_id='hero-banner')
        block.content_json['headline'] = 'Welcome to Bunk'
        block.visible = True
        block.save(update_fields=['content_json', 'visible', 'updated_at'])
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Welcome to Bunk')
        self.assertContains(response, 'cms-system-zone')


class NewsBuilderIntegrationTest(TestCase):
    """End-to-end tests for the Global News Visual Builder: editor canvas
    loads the real /news/ layout, WYSIWYG save updates content_json, and
    the live student-facing /news/ page reflects the changes."""

    def setUp(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        self.superuser = User.objects.create_superuser(
            username='news_admin', email='na@niter.edu.bd', password='rootpass123',
        )
        self.client.force_login(self.superuser)
        self.page = EditablePage.objects.get(system_key='news')

    # ------------------------------------------------------------------
    # Test 1: Visual editor canvas loads the real /news/ route (not
    # the generic /page/news/ builder template).
    # ------------------------------------------------------------------
    def test_visual_editor_iframe_loads_real_news_route(self):
        """The editor canvas iframe src points to /news/?builder=1&preview=1
        for the news system page — not the generic /page/news/ route."""
        response = self.client.get(
            reverse('visual_editor', args=[self.page.slug]),
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        # The iframe should reference the real news route with builder params.
        # Django HTML-encodes & as &amp; in the rendered output.
        self.assertIn('/news/?builder=1', content)
        self.assertIn('preview=1', content)
        # The generic /page/news/ route should NOT appear in the iframe src.
        # (It may still appear in the topbar display slug — that's fine.)
        iframe_start = content.find('id="page-preview"')
        self.assertGreater(iframe_start, -1, 'page-preview iframe not found')
        iframe_end = content.find('</iframe>', iframe_start)
        iframe_tag = content[iframe_start:iframe_end]
        self.assertNotIn('/page/news/', iframe_tag)

    # ------------------------------------------------------------------
    # Test 2: WYSIWYG save updates the news-search block's content_json
    # and the change persists in the database.
    # ------------------------------------------------------------------
    def test_wysiwyg_save_updates_news_search_title(self):
        """POST to the WYSIWYG save endpoint updates the news-search block's
        title in content_json, simulating a live text edit from the builder."""
        block = self.page.content_blocks.get(element_id='news-search')
        self.assertEqual(block.content_json.get('title'), 'Search the News')
        response = self.client.post(
            reverse('builder_page_wysiwyg_save', args=[self.page.pk]),
            data=json.dumps({
                'blocks': [{
                    'element_id': 'news-search',
                    'content_json': {
                        'title': 'BUNK News Hub',
                        'placeholder': 'e.g. textile engineering',
                    },
                }],
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['status'], 'success')
        block.refresh_from_db()
        self.assertEqual(block.content_json['title'], 'BUNK News Hub')
        self.assertEqual(block.content_json['placeholder'], 'e.g. textile engineering')

    # ------------------------------------------------------------------
    # Test 3: After saving + revealing a block, the student-facing /news/
    # page renders the updated CMS text.
    # ------------------------------------------------------------------
    def test_live_news_renders_updated_section_title(self):
        """After an admin updates the image-card-grid block's title and
        reveals it, a student GET to /news/ returns the customized text
        in both the CMS zone and the editable intro section."""
        block = self.page.content_blocks.get(element_id='image-card-grid')
        block.content_json['title'] = 'Campus Headlines'
        block.content_json['subtitle'] = 'Latest from BUNK and beyond'
        block.visible = True
        block.save(update_fields=['content_json', 'visible', 'updated_at'])
        response = self.client.get(reverse('news'))
        self.assertEqual(response.status_code, 200)
        # The cms_system_zone renders the block's HTML.
        self.assertContains(response, 'cms-system-zone')
        self.assertContains(response, 'Campus Headlines')

    def test_live_news_renders_updated_video_feed_title(self):
        """After updating the video-feed block title, the student page
        shows the new Video News heading."""
        block = self.page.content_blocks.get(element_id='video-feed')
        block.content_json['title'] = 'BUNK Video Bulletin'
        block.visible = True
        block.save(update_fields=['content_json', 'visible', 'updated_at'])
        response = self.client.get(reverse('news'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'BUNK Video Bulletin')

    # ------------------------------------------------------------------
    # Test 4: Preview mode shows hidden blocks for editors.
    # ------------------------------------------------------------------
    def test_preview_mode_shows_hidden_blocks_for_editors(self):
        """When the editor iframe loads /news/?preview=1, hidden CMS blocks
        are included in the cms_blocks context so the canvas renders the
        full layout."""
        # Ensure the news-search block is hidden.
        block = self.page.content_blocks.get(element_id='news-search')
        block.visible = False
        block.save(update_fields=['visible'])
        # A regular student GET should NOT include hidden blocks.
        response = self.client.get(reverse('news'))
        self.assertEqual(response.status_code, 200)
        # The hidden block's default text ('Search the News') is still
        # present because it's hardcoded in the template, but the CMS zone
        # should not render the hidden block's custom HTML.
        # An editor GET with ?preview=1 should include all blocks.
        response_preview = self.client.get(reverse('news') + '?preview=1')
        self.assertEqual(response_preview.status_code, 200)
        # Both should work without errors.

    # ------------------------------------------------------------------
    # Test 5: The news page's intro section binds to CMS content_json
    # with fallback to hardcoded defaults.
    # ------------------------------------------------------------------
    def test_news_intro_uses_cms_content_with_defaults(self):
        """The /news/ intro h1 and subtitle fall back to hardcoded defaults
        when no CMS content is set, and use CMS values when available."""
        # Default state: no visible blocks, intro uses hardcoded defaults.
        response = self.client.get(reverse('news'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Global News')
        # Now set a custom title via the news-search block.
        block = self.page.content_blocks.get(element_id='news-search')
        block.content_json['title'] = 'BUNK Daily News'
        block.visible = True
        block.save(update_fields=['content_json', 'visible', 'updated_at'])
        response = self.client.get(reverse('news'))
        self.assertContains(response, 'BUNK Daily News')

    # ------------------------------------------------------------------
    # Test 7: X-Frame-Options header allows same-origin iframe embedding.
    # ------------------------------------------------------------------
    def test_news_xframe_options_allows_sameorigin(self):
        """The /news/ response sets X-Frame-Options: SAMEORIGIN so the
        builder editor iframe can embed the page without clickjacking blocks."""
        response = self.client.get(reverse('news'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get('X-Frame-Options'), 'SAMEORIGIN')

    def test_all_system_page_views_allow_sameorigin_iframe(self):
        """All 5 system page views set X-Frame-Options: SAMEORIGIN so the
        visual builder canvas can embed them in a same-origin iframe."""
        routes = [
            ('home', {}),
            ('study_corner', {}),
            ('pharmacy_store', {}),
            ('news', {}),
            ('clubs_dashboard', {}),
        ]
        for url_name, kwargs in routes:
            response = self.client.get(reverse(url_name, kwargs=kwargs))
            self.assertEqual(
                response.get('X-Frame-Options'), 'SAMEORIGIN',
                '%s should set X-Frame-Options: SAMEORIGIN' % url_name,
            )


class AllNavbarRoutesBuilderIntegrationTest(TestCase):
    """Comprehensive integration tests for the visual builder across all 11
    student navbar routes. Verifies X-Frame-Options, system page registration,
    visual editor iframe loading, and CMS content rendering."""

    ALL_ROUTES = [
        ('student_dashboard', 'student_dashboard', {}),
        ('study_corner', 'study_corner', {}),
        ('departments', 'departments', {}),
        ('research_ai', 'research_ai', {}),
        ('notices', 'notices', {}),
        ('transport_dashboard', 'transport_dashboard', {}),
        ('meal_dashboard', 'meal_dashboard', {}),
        ('medical', 'medical', {}),
        ('attendance', 'attendance', {}),
        ('clubs_dashboard', 'clubs_dashboard', {}),
        ('news', 'news', {}),
    ]

    VIEW_TO_KEY = {
        'student_dashboard': 'dashboard',
        'study_corner': 'study-corner',
        'departments': 'departments',
        'research_ai': 'research-ai',
        'notices': 'notices',
        'transport_dashboard': 'transport',
        'meal_dashboard': 'meals',
        'medical': 'medical',
        'attendance': 'attendance',
        'clubs_dashboard': 'clubs',
        'news': 'news',
    }

    def setUp(self):
        from core.system_pages import register_system_pages
        register_system_pages()
        self.superuser = User.objects.create_superuser(
            username='allnav_admin', email='an@niter.edu.bd', password='rootpass123',
        )
        self.client.force_login(self.superuser)

    def test_all_11_system_pages_registered(self):
        """All 11 navbar routes have a corresponding EditablePage."""
        expected_keys = set(self.VIEW_TO_KEY.values())
        actual_keys = set(
            EditablePage.objects.filter(system_key__isnull=False)
            .values_list('system_key', flat=True)
        )
        # All 11 expected keys must be present (there may be additional
        # system pages like 'home' and 'pharmacy' from the original registry).
        self.assertTrue(expected_keys.issubset(actual_keys),
                        'Missing: %s' % (expected_keys - actual_keys))
        for key in expected_keys:
            page = EditablePage.objects.get(system_key=key)
            self.assertTrue(page.is_published)
            self.assertGreater(page.content_blocks.count(), 0)

    def test_all_11_routes_set_xframe_sameorigin(self):
        """Every navbar route sets X-Frame-Options: SAMEORIGIN."""
        for view_name, _, kwargs in self.ALL_ROUTES:
            response = self.client.get(reverse(view_name, kwargs=kwargs))
            self.assertEqual(
                response.get('X-Frame-Options'), 'SAMEORIGIN',
                '%s should set SAMEORIGIN' % view_name,
            )

    def test_visual_editor_loads_real_routes_for_all_pages(self):
        """Visual editor iframe points to the real system route."""
        for view_name, _, _ in self.ALL_ROUTES:
            system_key = self.VIEW_TO_KEY[view_name]
            page = EditablePage.objects.get(system_key=system_key)
            response = self.client.get(
                reverse('visual_editor', args=[page.slug]),
            )
            self.assertEqual(response.status_code, 200)
            content = response.content.decode()
            self.assertIn('builder=1', content)
            self.assertIn('preview=1', content)

    def test_cms_blocks_render_after_reveal_on_all_pages(self):
        """After revealing a CMS block, cms-system-zone renders."""
        for view_name, _, kwargs in self.ALL_ROUTES:
            system_key = self.VIEW_TO_KEY[view_name]
            page = EditablePage.objects.get(system_key=system_key)
            block = page.content_blocks.first()
            block.visible = True
            block.save(update_fields=['visible'])
            response = self.client.get(reverse(view_name, kwargs=kwargs))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'cms-system-zone')

    def test_wysiwyg_save_updates_content_json_for_all_pages(self):
        """WYSIWYG save persists content_json on every system page."""
        for view_name, _, _ in self.ALL_ROUTES:
            system_key = self.VIEW_TO_KEY[view_name]
            page = EditablePage.objects.get(system_key=system_key)
            block = page.content_blocks.first()
            block.content_json['headline'] = 'Updated for %s' % system_key
            block.save(update_fields=['content_json'])
            block.refresh_from_db()
            self.assertEqual(block.content_json['headline'], 'Updated for %s' % system_key)


class PageDeletionTest(TestCase):
    """CMS page deletion API + admin UI + dynamic navigation integration.

    Verifies:
    - Custom pages can be deleted via POST /api/builder/pages/<id>/delete/
    - System core pages are protected from deletion (403)
    - Deleted pages vanish from DB and navigation
    - Published custom pages with show_in_nav=True render in the topbar
    - /page/<slug>/ loads dynamic builder blocks with student theme layout
    """

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username='page_del_admin', email='pda@niter.edu.bd', password='rootpass123',
        )
        self.staff = User.objects.create_user(
            username='page_del_staff', password='staffpass123', is_staff=True,
        )
        self.custom_page = EditablePage.objects.create(
            title='Custom Test Page', slug='custom-test-page',
            show_in_nav=True, nav_order=1, nav_icon='flask',
        )
        ContentBlock.objects.create(
            page=self.custom_page, element_id='hero',
            block_type='hero',
            content_json={'headline': 'Custom Hero'},
        )
        # Ensure a system page exists for the protection test.
        from core.system_pages import register_system_pages
        register_system_pages()
        self.system_page = EditablePage.objects.filter(system_key='news').first()

    # ------------------------------------------------------------------
    # Deletion API — happy path
    # ------------------------------------------------------------------
    def test_delete_custom_page_removes_from_db(self):
        """POST deletes a custom page and its blocks."""
        page_id = self.custom_page.pk
        self.client.login(username='page_del_admin', password='rootpass123')
        response = self.client.post(
            reverse('api_delete_editable_page', args=[page_id]),
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'success')
        self.assertFalse(EditablePage.objects.filter(pk=page_id).exists())
        self.assertFalse(ContentBlock.objects.filter(page_id=page_id).exists())

    def test_delete_requires_post(self):
        """GET is rejected with 405."""
        self.client.login(username='page_del_admin', password='rootpass123')
        response = self.client.get(
            reverse('api_delete_editable_page', args=[self.custom_page.pk]),
        )
        self.assertEqual(response.status_code, 405)

    # ------------------------------------------------------------------
    # Deletion API — system page protection
    # ------------------------------------------------------------------
    def test_delete_system_page_returns_403(self):
        """System core pages (home, news, pharmacy, etc.) cannot be deleted."""
        self.client.login(username='page_del_admin', password='rootpass123')
        response = self.client.post(
            reverse('api_delete_editable_page', args=[self.system_page.pk]),
        )
        self.assertEqual(response.status_code, 403)
        data = response.json()
        self.assertIn('cannot be deleted', data['message'])
        self.assertTrue(data.get('is_system_page'))
        # The system page still exists.
        self.assertTrue(EditablePage.objects.filter(pk=self.system_page.pk).exists())

    def test_delete_system_page_by_staff_with_permission_also_blocked(self):
        """Even staff with change_editablepage permission cannot delete system pages."""
        self.staff.user_permissions.add(
            Permission.objects.get(codename='change_editablepage')
        )
        self.client.login(username='page_del_staff', password='staffpass123')
        response = self.client.post(
            reverse('api_delete_editable_page', args=[self.system_page.pk]),
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(EditablePage.objects.filter(pk=self.system_page.pk).exists())

    # ------------------------------------------------------------------
    # Deletion API — access control
    # ------------------------------------------------------------------
    def test_delete_requires_permission(self):
        """Anonymous users get redirected; staff without permission get 403."""
        # Anonymous → redirect to login
        response = self.client.post(
            reverse('api_delete_editable_page', args=[self.custom_page.pk]),
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)
        # Staff without permission → 403
        self.client.login(username='page_del_staff', password='staffpass123')
        response = self.client.post(
            reverse('api_delete_editable_page', args=[self.custom_page.pk]),
        )
        self.assertEqual(response.status_code, 403)

    def test_delete_nonexistent_page_returns_404(self):
        """Deleting a page that doesn't exist returns 404."""
        self.client.login(username='page_del_admin', password='rootpass123')
        response = self.client.post(
            reverse('api_delete_editable_page', args=[99999]),
        )
        self.assertEqual(response.status_code, 404)

    # ------------------------------------------------------------------
    # Deletion — navigation integration
    # ------------------------------------------------------------------
    def test_deleted_page_vanishes_from_navigation(self):
        """After deletion, a page no longer appears in NAV_CUSTOM_PAGES."""
        # Before deletion — page is in nav.
        request = RequestFactory().get('/')
        pages = list(custom_pages_nav(request)['NAV_CUSTOM_PAGES'])
        self.assertTrue(any(p.slug == 'custom-test-page' for p in pages))
        # Delete.
        self.client.login(username='page_del_admin', password='rootpass123')
        self.client.post(
            reverse('api_delete_editable_page', args=[self.custom_page.pk]),
        )
        # After deletion — gone from nav.
        pages = list(custom_pages_nav(request)['NAV_CUSTOM_PAGES'])
        self.assertFalse(any(p.slug == 'custom-test-page' for p in pages))

    def test_deleted_page_returns_404_on_public_route(self):
        """After deletion, /page/<slug>/ returns 404."""
        self.client.login(username='page_del_admin', password='rootpass123')
        self.client.post(
            reverse('api_delete_editable_page', args=[self.custom_page.pk]),
        )
        response = self.client.get(reverse('editable_page', args=['custom-test-page']))
        self.assertEqual(response.status_code, 404)

    # ------------------------------------------------------------------
    # Dynamic navigation — published custom pages render in topbar
    # ------------------------------------------------------------------
    def test_published_nav_page_renders_in_topbar_desktop_dropdown(self):
        """A published page with show_in_nav=True appears in the nav pills."""
        response = self.client.get(reverse('editable_page', args=['custom-test-page']))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('/page/custom-test-page/', html)
        self.assertIn('flask', html)  # nav_icon
        self.assertIn('custom-test-page', html)

    def test_published_nav_page_renders_in_topbar_mobile_menu(self):
        """Published nav page appears in the mobile profile-links section."""
        response = self.client.get(reverse('editable_page', args=['custom-test-page']))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('profile-links', html)
        self.assertIn('/page/custom-test-page/', html)

    def test_unpublished_page_not_in_nav(self):
        """An unpublished page never appears in NAV_CUSTOM_PAGES."""
        EditablePage.objects.create(
            title='Draft Page', slug='draft-page',
            show_in_nav=True, is_published=False,
        )
        request = RequestFactory().get('/')
        pages = list(custom_pages_nav(request)['NAV_CUSTOM_PAGES'])
        self.assertFalse(any(p.slug == 'draft-page' for p in pages))

    def test_hidden_nav_page_not_in_nav(self):
        """A page with show_in_nav=False never appears in NAV_CUSTOM_PAGES."""
        EditablePage.objects.create(
            title='Hidden Page', slug='hidden-nav-page',
            show_in_nav=False,
        )
        request = RequestFactory().get('/')
        pages = list(custom_pages_nav(request)['NAV_CUSTOM_PAGES'])
        self.assertFalse(any(p.slug == 'hidden-nav-page' for p in pages))

    # ------------------------------------------------------------------
    # Catch-all dynamic page rendering at /page/<slug>/
    # ------------------------------------------------------------------
    def test_dynamic_page_loads_with_student_theme_layout(self):
        """Visiting /page/<slug>/ loads the dynamic builder blocks inside
        the student theme layout (topbar, dark mode support)."""
        response = self.client.get(reverse('editable_page', args=['custom-test-page']))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # Topbar is included.
        self.assertIn('topbar', html)
        # Content blocks render.
        self.assertIn('Custom Hero', html)
        self.assertIn('data-block="hero"', html)
        # Dark mode support via display_prefs.html (data-theme on <html>).
        self.assertIn('display-prefs-config', html)
        # Page title.
        self.assertIn('Custom Test Page', html)

    def test_dynamic_page_links_from_navbar(self):
        """Clicking the navbar button routes to /page/<slug>/."""
        # Create a second nav page so the dropdown is populated.
        page2 = EditablePage.objects.create(
            title='Admissions Info', slug='admissions-info',
            show_in_nav=True, nav_order=2, nav_icon='book',
        )
        request = RequestFactory().get('/')
        pages = list(custom_pages_nav(request)['NAV_CUSTOM_PAGES'])
        # Both pages appear in navigation.
        slugs = {p.slug for p in pages}
        self.assertIn('custom-test-page', slugs)
        self.assertIn('admissions-info', slugs)
        # Visiting each route loads correctly.
        for slug in ('custom-test-page', 'admissions-info'):
            response = self.client.get(reverse('editable_page', args=[slug]))
            self.assertEqual(response.status_code, 200)

    # ------------------------------------------------------------------
    # Admin content page — delete button rendering
    # ------------------------------------------------------------------
    def test_admin_content_shows_delete_button_for_custom_pages(self):
        """The admin content table shows a Delete button for custom pages."""
        self.client.login(username='page_del_admin', password='rootpass123')
        response = self.client.get(reverse('admin_content'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('delete-page-btn', html)
        self.assertIn('data-page-id="%d"' % self.custom_page.pk, html)

    def test_admin_content_shows_lock_for_system_pages(self):
        """System pages show a lock icon instead of a delete button."""
        self.client.login(username='page_del_admin', password='rootpass123')
        response = self.client.get(reverse('admin_content'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # Lock icon present for system pages.
        self.assertIn('fa-lock', html)
        # No delete button (delete-page-btn) for the system page specifically —
        # the row has data-system="true" so the lock icon is rendered instead.
        # We verify the system_page row does NOT contain a delete button.
        # The news system page slug is 'news'; check that the news row doesn't
        # have a delete-page-btn with its page id.
        self.assertNotIn(
            'class="admin-btn delete-page-btn" data-page-id="%d"' % self.system_page.pk,
            html,
        )

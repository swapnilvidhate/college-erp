import json
import logging
import os
import re
import requests
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render, reverse
from django.views.decorators.csrf import csrf_exempt

from .EmailBackend import EmailBackend
from .models import (
    Attendance, AttendanceReport, Book, Course, CustomUser, FeedbackStaff, FeedbackStudent,
    LeaveReportStaff, LeaveReportStudent, Session, Staff, Student, Subject,
)

# Create your views here.
logger = logging.getLogger(__name__)


def _admin_count_answer(user, question):
    """Answer supported organization-wide count questions from the database."""
    text = question.lower()
    count_words = ('how many', 'total', 'count', 'number of', 'kitne', 'kitni', 'kul', 'sankhya')
    if not any(word in text for word in count_words):
        return None

    hindi = any(word in text for word in ('kitne', 'kitni', 'kul', 'sankhya'))
    if 'leave' in text or 'chhutti' in text or 'छुट्टी' in text:
        if str(user.user_type) != '1':
            return None
        if 'staff' in text:
            leave_query = LeaveReportStaff.objects
            label = 'staff leave requests'
        elif 'student' in text:
            leave_query = LeaveReportStudent.objects
            label = 'student leave requests'
        else:
            leave_query = None
            label = 'leave requests'
        if any(word in text for word in ('pending', 'awaiting', 'not approved', 'baaki')):
            count = (leave_query.filter(status=0).count() if leave_query else
                     LeaveReportStaff.objects.filter(status=0).count() + LeaveReportStudent.objects.filter(status=0).count())
            label = 'pending ' + label
        else:
            count = (leave_query.count() if leave_query else
                     LeaveReportStaff.objects.count() + LeaveReportStudent.objects.count())
        return ('ERP me total %s %s hain.' if hindi else 'There are %s %s in the ERP.') % (count, label)

    if 'feedback' in text:
        if str(user.user_type) != '1':
            return None
        if 'staff' in text:
            count = FeedbackStaff.objects.count()
            label = 'staff feedback messages'
        elif 'student' in text:
            count = FeedbackStudent.objects.count()
            label = 'student feedback messages'
        else:
            count = FeedbackStaff.objects.count() + FeedbackStudent.objects.count()
            label = 'feedback messages'
        return ('ERP me total %s %s hain.' if hindi else 'There are %s %s in the ERP.') % (count, label)

    count_items = (
        (('staff', 'faculty', 'employee'), Staff.objects.count, 'staff members', 'staff members'),
        (('student', 'students'), Student.objects.count, 'students', 'students'),
        (('course', 'courses'), Course.objects.count, 'courses', 'courses'),
        (('subject', 'subjects'), Subject.objects.count, 'subjects', 'subjects'),
        (('book', 'books', 'library'), Book.objects.count, 'library books', 'library books'),
        (('session', 'sessions', 'academic year'), Session.objects.count, 'academic sessions', 'academic sessions'),
        (('attendance',), AttendanceReport.objects.count, 'attendance records', 'attendance records'),
    )
    for terms, count_query, hindi_label, english_label in count_items:
        if any(term in text for term in terms):
            if str(user.user_type) != '1':
                return None
            count = count_query()
            if hindi:
                return 'ERP me total %s %s hain.' % (count, hindi_label)
            return 'There are %s %s in the ERP.' % (count, english_label)

    return None


def _user_presence_answer(user, question):
    """Verify a user by exact email; only administrators may check other accounts."""
    text = question.lower()
    email_match = re.search(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', question)
    lookup_intent = any(term in text for term in (
        'erp me hai', 'erp mein hai', 'in our erp', 'in the erp',
        'registered', 'account exists', 'is this user', 'user hai',
        'available hai', 'available or not', 'hai ya nahi', 'maujood',
    )) or bool(email_match and any(term in text for term in (
        'available', 'exists', 'registered', 'account', 'staff or student', 'student ya staff',
    )))
    if not lookup_intent:
        return None
    if str(user.user_type) != '1':
        return 'Only an administrator can verify whether another person has an ERP account.'
    if not email_match:
        return 'Please ask with the exact email address to check whether that account is registered in the ERP.'

    account = CustomUser.objects.filter(email__iexact=email_match.group(0)).first()
    if not account:
        return 'No ERP account was found for that email address.'
    account_role = {'1': 'administrator', '2': 'staff member', '3': 'student'}.get(str(account.user_type), 'unknown role')
    if not account.is_active:
        return 'An ERP account exists for that email, with the role %s, but the account is inactive.' % account_role
    return 'Yes. An active ERP account exists for that email as a %s.' % account_role


def _dashboard_data_for_user(user):
    """Build a compact, role-scoped snapshot of facts shown on the user's dashboard."""
    role = str(user.user_type)
    if role == '1':
        courses = Course.objects.all().order_by('name')[:100]
        subjects = Subject.objects.select_related('course').all().order_by('name')[:100]
        return {
            'role': 'administrator',
            'totals': {
                'staff': Staff.objects.count(),
                'students': Student.objects.count(),
                'courses': Course.objects.count(),
                'subjects': Subject.objects.count(),
                'attendance_sessions': Attendance.objects.count(),
            },
            'students_and_subjects_by_course': [
                {
                    'course': course.name,
                    'students': Student.objects.filter(course=course).count(),
                    'subjects': Subject.objects.filter(course=course).count(),
                }
                for course in courses
            ],
            'attendance_sessions_by_subject': [
                {
                    'subject': subject.name,
                    'course': subject.course.name,
                    'attendance_sessions': Attendance.objects.filter(subject=subject).count(),
                }
                for subject in subjects
            ],
            'note': 'Aggregate dashboard figures only; no student names, emails, or addresses.',
        }

    if role == '2':
        staff = Staff.objects.filter(admin=user).select_related('course').first()
        if not staff:
            return {'role': 'staff', 'error': 'Staff dashboard profile is not set up.'}
        subjects = Subject.objects.filter(staff=staff).select_related('course').order_by('name')[:100]
        return {
            'role': 'staff member',
            'course': staff.course.name if staff.course_id else None,
            'totals': {
                'students_in_assigned_course': Student.objects.filter(course=staff.course).count() if staff.course_id else 0,
                'assigned_subjects': Subject.objects.filter(staff=staff).count(),
                'attendance_sessions_for_assigned_subjects': Attendance.objects.filter(subject__staff=staff).count(),
                'own_leave_applications': LeaveReportStaff.objects.filter(staff=staff).count(),
            },
            'attendance_sessions_by_assigned_subject': [
                {
                    'subject': subject.name,
                    'attendance_sessions': Attendance.objects.filter(subject=subject).count(),
                }
                for subject in subjects
            ],
        }

    if role == '3':
        student = Student.objects.filter(admin=user).select_related('course', 'session').first()
        if not student:
            return {'role': 'student', 'error': 'Student dashboard profile is not set up.'}
        reports = AttendanceReport.objects.filter(student=student)
        total = reports.count()
        present = reports.filter(status=True).count()
        subject_facts = []
        for subject in Subject.objects.filter(course=student.course).order_by('name')[:100]:
            subject_reports = reports.filter(attendance__subject=subject)
            subject_facts.append({
                'subject': subject.name,
                'present': subject_reports.filter(status=True).count(),
                'absent': subject_reports.filter(status=False).count(),
            })
        return {
            'role': 'student',
            'course': student.course.name if student.course_id else None,
            'academic_session': str(student.session) if student.session_id else None,
            'totals': {
                'attendance_records': total,
                'present': present,
                'absent': total - present,
                'attendance_percentage': round((present / total) * 100) if total else 0,
                'subjects': Subject.objects.filter(course=student.course).count() if student.course_id else 0,
            },
            'attendance_by_subject': subject_facts,
            'note': 'Only this signed-in student’s own dashboard information.',
        }

    return {'role': 'unknown'}


def _requested_module_data(user, question):
    """Fetch only the requested leave, attendance, or feedback data within role scope."""
    text = question.lower()
    role = str(user.user_type)
    result = {}

    staff_terms = ('staff', 'faculty', 'teacher', 'teachers', 'staff member')
    staff_detail_terms = ('name', 'names', 'naam', 'who', 'list', 'kaun', 'kon', 'subject', 'teach', 'padh', 'session', 'member', 'class', 'course')
    if any(term in text for term in staff_terms) and any(term in text for term in staff_detail_terms):
        if role == '1':
            staff_rows = Staff.objects.select_related('admin', 'course').order_by('admin__first_name', 'admin__last_name')[:100]
        elif role == '2':
            staff_rows = Staff.objects.filter(admin=user).select_related('admin', 'course')
        else:
            student = Student.objects.filter(admin=user).select_related('course').first()
            staff_rows = Staff.objects.filter(course=student.course) if student and student.course_id else Staff.objects.none()
            staff_rows = staff_rows.select_related('admin', 'course').order_by('admin__first_name', 'admin__last_name')[:100]

        staff_directory = []
        for staff in staff_rows:
            subjects = list(Subject.objects.filter(staff=staff).order_by('name').values_list('name', flat=True))
            sessions = Attendance.objects.filter(subject__staff=staff).values_list(
                'session__start_year', 'session__end_year'
            ).distinct()
            staff_directory.append({
                'name': staff.admin.get_full_name().strip() or 'Name not set',
                'course': staff.course.name if staff.course_id else None,
                'subjects_taught': subjects,
                'sessions_recorded_for_teaching': [
                    '%s to %s' % (start, end) for start, end in sessions
                ],
            })
        result['staff_directory'] = staff_directory
        result['staff_directory_scope'] = (
            'All staff for administrator; only the signed-in staff member for staff; '
            'only staff in the signed-in student’s course for students. '
            'Teaching sessions are inferred from sessions with attendance recorded.'
        )

    if any(term in text for term in ('leave', 'chhutti', ' छुट्टी', 'leave request')):
        status_names = {0: 'pending', 1: 'approved', -1: 'rejected'}
        if role == '1':
            staff_leaves = list(LeaveReportStaff.objects.select_related('staff__admin').order_by('-created_at')[:30])
            student_leaves = list(LeaveReportStudent.objects.select_related('student__admin').order_by('-created_at')[:30])
            result['leave_requests'] = {
                'total_staff_requests': LeaveReportStaff.objects.count(),
                'total_student_requests': LeaveReportStudent.objects.count(),
                'pending_staff': LeaveReportStaff.objects.filter(status=0).count(),
                'pending_students': LeaveReportStudent.objects.filter(status=0).count(),
                'recent_staff_requests': [
                    {'name': str(item.staff.admin), 'date_requested': item.date,
                     'reason': item.message[:700], 'status': status_names.get(item.status, 'unknown')}
                    for item in staff_leaves
                ],
                'recent_student_requests': [
                    {'name': str(item.student.admin), 'date_requested': item.date,
                     'reason': item.message[:700], 'status': status_names.get(item.status, 'unknown')}
                    for item in student_leaves
                ],
            }
        elif role == '2':
            staff = Staff.objects.filter(admin=user).first()
            if staff:
                rows = LeaveReportStaff.objects.filter(staff=staff).order_by('-created_at')[:30]
                result['own_leave_requests'] = [
                    {'date_requested': item.date, 'reason': item.message[:700],
                     'status': status_names.get(item.status, 'unknown')}
                    for item in rows
                ]
        elif role == '3':
            student = Student.objects.filter(admin=user).first()
            if student:
                rows = LeaveReportStudent.objects.filter(student=student).order_by('-created_at')[:30]
                result['own_leave_requests'] = [
                    {'date_requested': item.date, 'reason': item.message[:700],
                     'status': status_names.get(item.status, 'unknown')}
                    for item in rows
                ]

    if any(term in text for term in ('attendance', 'hajiri', 'present', 'absent')):
        rows = AttendanceReport.objects.select_related(
            'student__admin', 'attendance__subject__course', 'attendance__session'
        ).order_by('-attendance__date')
        if role == '2':
            rows = rows.filter(attendance__subject__staff__admin=user)
        elif role == '3':
            rows = rows.filter(student__admin=user)
        result['attendance_report'] = [
            {
                'student': str(item.student),
                'subject': item.attendance.subject.name,
                'course': item.attendance.subject.course.name,
                'session': str(item.attendance.session),
                'date': str(item.attendance.date),
                'status': 'present' if item.status else 'absent',
            }
            for item in rows[:50]
        ]
        result['attendance_report_total_records'] = rows.count()
        result['attendance_report_scope'] = 'Latest 50 records within the signed-in role permissions.'

    if any(term in text for term in ('feedback', 'suggestion', 'shikayat', 'complaint')):
        if role == '1':
            result['staff_feedback_total'] = FeedbackStaff.objects.count()
            result['student_feedback_total'] = FeedbackStudent.objects.count()
            result['staff_feedback_pending_reply'] = FeedbackStaff.objects.filter(reply='').count()
            result['student_feedback_pending_reply'] = FeedbackStudent.objects.filter(reply='').count()
            staff_feedback = FeedbackStaff.objects.select_related('staff__admin', 'staff__course').order_by('-created_at')[:30]
            student_feedback = FeedbackStudent.objects.select_related('student__admin', 'student__session').order_by('-created_at')[:30]
            result['staff_feedback'] = [
                {'sender': str(item.staff.admin), 'course': str(item.staff.course),
                 'submitted_at': item.created_at.strftime('%Y-%m-%d'),
                 'message': item.feedback[:700], 'reply_status': 'replied' if item.reply else 'pending reply',
                 'reply': item.reply[:500]}
                for item in staff_feedback
            ]
            result['student_feedback'] = [
                {'sender': str(item.student.admin), 'session': str(item.student.session),
                 'submitted_at': item.created_at.strftime('%Y-%m-%d'),
                 'message': item.feedback[:700], 'reply_status': 'replied' if item.reply else 'pending reply',
                 'reply': item.reply[:500]}
                for item in student_feedback
            ]
        elif role == '2':
            staff = Staff.objects.filter(admin=user).first()
            if staff:
                rows = FeedbackStaff.objects.filter(staff=staff).order_by('-created_at')[:30]
                result['own_feedback'] = [
                    {'submitted_at': item.created_at.strftime('%Y-%m-%d'),
                     'message': item.feedback[:700], 'reply': item.reply[:500]}
                    for item in rows
                ]
        elif role == '3':
            student = Student.objects.filter(admin=user).first()
            if student:
                rows = FeedbackStudent.objects.filter(student=student).order_by('-created_at')[:30]
                result['own_feedback'] = [
                    {'submitted_at': item.created_at.strftime('%Y-%m-%d'),
                     'message': item.feedback[:700], 'reply': item.reply[:500]}
                    for item in rows
                ]
    return result


@login_required
def erp_chat_support(request):
    """Role-aware ERP help chat with only role-authorized, requested data."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST request required.'}, status=405)

    error_code = 'unknown'
    error_message = 'No provider detail returned'
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    message = payload.get('message', '')
    history = payload.get('history', [])
    if not isinstance(message, str) or not message.strip() or len(message) > 1200:
        return JsonResponse({'error': 'Message must be between 1 and 1200 characters.'}, status=400)

    role_names = {'1': 'administrator', '2': 'staff member', '3': 'student'}
    role = role_names.get(str(request.user.user_type))
    if not role:
        return JsonResponse({'error': 'Your account role is not supported.'}, status=403)

    user_presence_answer = _user_presence_answer(request.user, message.strip())
    if user_presence_answer:
        return JsonResponse({'answer': user_presence_answer})

    count_answer = _admin_count_answer(request.user, message.strip())
    if count_answer:
        return JsonResponse({'answer': count_answer})

    dashboard_data = _dashboard_data_for_user(request.user)
    module_data = _requested_module_data(request.user, message.strip())

    api_key = os.environ.get('GEMINI_API_KEY', '')
    if not api_key:
        return JsonResponse({'error': 'AI chat is not configured yet. Add GEMINI_API_KEY to your local .env file.'}, status=503)

    safe_history = []
    if isinstance(history, list):
        for item in history[-8:]:
            if (isinstance(item, dict) and item.get('role') in ('user', 'assistant')
                    and isinstance(item.get('content'), str)):
                safe_history.append({
                    'role': item['role'],
                    'content': item['content'][:1200],
                })
    safe_history.append({'role': 'user', 'content': message.strip()})
    transcript = '\n'.join(
        ('User: ' if item['role'] == 'user' else 'Assistant: ') + item['content']
        for item in safe_history
    ) + '\nAssistant:'

    instructions = (
        'You are College ERP Help, a concise support assistant. '
        'The signed-in user role is ' + role + '. '
        'Guide only this role using the College ERP pages and workflows. '
        'Administrator pages include dashboard, courses, subjects, sessions, staff, students, '
        'attendance, leave and feedback management. Staff pages include dashboard, profile, '
        'take/update attendance, add/edit results, leave, feedback and library book issuing. '
        'Student pages include dashboard, profile, attendance, results, leave, feedback, '
        'notifications and viewing books. Give step-by-step navigation when useful. '
        'Do not claim to have changed records or performed actions. Do not request passwords. '
        'The application supplies a verified, role-scoped dashboard snapshot below. Answer '
        'questions about dashboard figures from that snapshot and do not invent missing values. '
        'Only use the signed-in user’s authorized data present in the snapshot. Do not infer or '
        'reveal other users’ private records. If a requested fact is absent, say it is not included '
        'in this dashboard snapshot and direct the user to the relevant ERP page. '
        'For leave requests, summarize the request and suggest what an administrator should '
        'review; never approve, reject, or change its status. For feedback, identify the sender '
        'only when the supplied role-scoped data includes it, summarize the message, and suggest '
        'a human follow-up. For attendance, report only the supplied records and recommend '
        'checking the source entry before correcting any discrepancy. '
        'If unsure, say so and direct them to the college administrator. '
        'Answer in the language used by the user.'
    )
    instructions += '\nVerified dashboard snapshot (current database values): ' + json.dumps(dashboard_data, ensure_ascii=False)
    if module_data:
        instructions += '\nRequested module data (role-filtered, current records): ' + json.dumps(module_data, ensure_ascii=False)
    try:
        api_response = requests.post(
            'https://generativelanguage.googleapis.com/v1beta/interactions',
            headers={'x-goog-api-key': api_key, 'Content-Type': 'application/json'},
            json={
                'model': os.environ.get('GEMINI_MODEL', 'gemini-flash-lite-latest'),
                'system_instruction': instructions,
                'input': transcript,
                'store': False,
            },
            timeout=30,
        )
        if not api_response.ok:
            try:
                provider_error = api_response.json().get('error', {})
                error_code = provider_error.get('code') or provider_error.get('status') or 'unknown'
                error_message = str(provider_error.get('message', error_message))[:300]
            except (ValueError, AttributeError, TypeError):
                error_code = 'unreadable_error'
            logger.warning('Gemini chat API returned HTTP %s (code=%s, message=%s)', api_response.status_code, error_code, error_message)
        api_response.raise_for_status()
        response_data = api_response.json()
        answer = ''.join(
            part.get('text', '')
            for step in response_data.get('steps', [])
            if step.get('type') == 'model_output'
            for part in step.get('content', [])
            if part.get('type') == 'text'
        ).strip()
        if not answer:
            raise ValueError('Empty AI response')
        return JsonResponse({'answer': answer})
    except requests.HTTPError as exc:
        status_code = exc.response.status_code if exc.response is not None else 'unknown'
        logger.warning('Gemini chat API request rejected (HTTP %s, code=%s)', status_code, error_code)
        if settings.DEBUG:
            return JsonResponse({'error': 'Gemini API returned HTTP %s (code: %s): %s' % (status_code, error_code, error_message)}, status=502)
        return JsonResponse({'error': 'AI support is temporarily unavailable. Please try again.'}, status=502)
    except requests.RequestException as exc:
        logger.warning('Gemini chat API request failed (%s)', exc.__class__.__name__)
        if settings.DEBUG:
            return JsonResponse({'error': 'Could not reach the Gemini API (%s). Check internet/network access.' % exc.__class__.__name__}, status=502)
        return JsonResponse({'error': 'AI support is temporarily unavailable. Please try again.'}, status=502)
    except ValueError:
        logger.warning('Gemini chat API returned no usable answer text')
        if settings.DEBUG:
            return JsonResponse({'error': 'The Gemini API returned no answer text.'}, status=502)
        return JsonResponse({'error': 'AI support is temporarily unavailable. Please try again.'}, status=502)


def login_page(request):
    if request.user.is_authenticated:
        if request.user.user_type == '1':
            return redirect(reverse("admin_home"))
        elif request.user.user_type == '2':
            return redirect(reverse("staff_home"))
        else:
            return redirect(reverse("student_home"))
    return render(request, 'main_app/login.html')


def doLogin(request, **kwargs):
    if request.method != 'POST':
        return HttpResponse("<h4>Denied</h4>")
    else:
        #Google recaptcha
        captcha_token = request.POST.get('g-recaptcha-response')
        captcha_url = "https://www.google.com/recaptcha/api/siteverify"
        captcha_key = "6LfTGD4qAAAAALtlli02bIM2MGi_V0cUYrmzGEGd"
        # captcha_key = "6LfHPwojAAAAAAtIjbi-7_N4fNf7Wp0LUiYlCDw_"  #server
        data = {
            'secret': captcha_key,
            'response': captcha_token
        }
        # Make request
        try:
            captcha_server = requests.post(url=captcha_url, data=data)
            response = json.loads(captcha_server.text)
            if response['success'] == False:
                messages.error(request, 'Invalid Captcha. Try Again')
                return redirect('/')
        except:
            messages.error(request, 'Captcha could not be verified. Try Again')
            return redirect('/')
        
        #Authenticate
        user = EmailBackend.authenticate(request, username=request.POST.get('email'), password=request.POST.get('password'))
        if user != None:
            login(request, user)
            
            # Handle "Remember Me" functionality
            remember_me = request.POST.get('remember')
            if remember_me:
                # Set session to expire when browser closes = False
                # Session will last for 30 days
                request.session.set_expiry(30 * 24 * 60 * 60)  # 30 days in seconds
            else:
                # Set session to expire when browser closes
                request.session.set_expiry(0)
            
            if user.user_type == '1':
                return redirect(reverse("admin_home"))
            elif user.user_type == '2':
                return redirect(reverse("staff_home"))
            else:
                return redirect(reverse("student_home"))
        else:
            messages.error(request, "Invalid details")
            return redirect("/")



def logout_user(request):
    if request.user != None:
        logout(request)
    return redirect("/")


@csrf_exempt
def get_attendance(request):
    subject_id = request.POST.get('subject')
    session_id = request.POST.get('session')
    try:
        subject = get_object_or_404(Subject, id=subject_id)
        session = get_object_or_404(Session, id=session_id)
        attendance = Attendance.objects.filter(subject=subject, session=session)
        attendance_list = []
        for attd in attendance:
            data = {
                    "id": attd.id,
                    "attendance_date": str(attd.date),
                    "session": attd.session.id
                    }
            attendance_list.append(data)
        return JsonResponse(json.dumps(attendance_list), safe=False)
    except Exception as e:
        return None


def showFirebaseJS(request):
    data = """
    // Give the service worker access to Firebase Messaging.
// Note that you can only use Firebase Messaging here, other Firebase libraries
// are not available in the service worker.
importScripts('https://www.gstatic.com/firebasejs/7.22.1/firebase-app.js');
importScripts('https://www.gstatic.com/firebasejs/7.22.1/firebase-messaging.js');

// Initialize the Firebase app in the service worker by passing in
// your app's Firebase config object.
// https://firebase.google.com/docs/web/setup#config-object
firebase.initializeApp({
    apiKey: "AIzaSyBarDWWHTfTMSrtc5Lj3Cdw5dEvjAkFwtM",
    authDomain: "sms-with-django.firebaseapp.com",
    databaseURL: "https://sms-with-django.firebaseio.com",
    projectId: "sms-with-django",
    storageBucket: "sms-with-django.appspot.com",
    messagingSenderId: "945324593139",
    appId: "1:945324593139:web:03fa99a8854bbd38420c86",
    measurementId: "G-2F2RXTL9GT"
});

// Retrieve an instance of Firebase Messaging so that it can handle background
// messages.
const messaging = firebase.messaging();
messaging.setBackgroundMessageHandler(function (payload) {
    const notification = JSON.parse(payload);
    const notificationOption = {
        body: notification.body,
        icon: notification.icon
    }
    return self.registration.showNotification(payload.notification.title, notificationOption);
});
    """
    return HttpResponse(data, content_type='application/javascript')


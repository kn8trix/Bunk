"""Seed realistic demo data for the social pages (forum, profiles, study groups, DMs).

    python manage.py seed_social_demo

Replaces existing forum threads, study groups and DM threads with demo content.
Users are reused when they exist (created otherwise). Profiles are updated with
demo bios, skills and interests.
"""
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from core.models import StudentProfile
from social.models import (
    DirectMessage,
    DMThread,
    ForumCategory,
    ForumPost,
    ForumThread,
    StudyGroup,
    StudyGroupMembership,
    StudyGroupNote,
    StudyGroupPost,
)


USERS = [
    # username, first_name, last_name, email, department, bio, skills, interests
    ('student', 'Demo', 'Student', 'student@niter.edu.bd', 'CSE',
     'CSE student at NITER. I build small web apps with Django and like helping classmates debug code.',
     'Python, Django, JavaScript', 'Web Dev, AI'),
    ('student1', 'Rafiul', 'Islam', 'student1@niter.edu.bd', 'CSE',
     'Front-end focused student. I enjoy clean UI, CSS layouts and turning designs into pages.',
     'HTML, CSS, JavaScript', 'Web Dev, Design'),
    ('student2', 'Fatema', 'Khan', 'student2@niter.edu.bd', 'CSE',
     'Data science enthusiast. I like working with Python, pandas and small ML projects.',
     'Python, SQL, Git', 'Data, AI'),
    ('student3', 'Nusrat', 'Jahan', 'student3@niter.edu.bd', 'IPE',
     'IPE student interested in robotics and lean manufacturing. Happy to explain maths to juniors.',
     'C++, MATLAB, Physics', 'Robotics, Research'),
    ('dr.chen', 'Michael', 'Chen', 'dr.chen@niter.edu.bd', 'FDAE',
     'Faculty member in the CSE department. I teach programming and mentor student projects.',
     'Git, Python, Research', 'Data, Teaching'),
    ('prof.rahman', 'Rafiq', 'Rahman', 'prof.rahman@niter.edu.bd', 'TEX',
     "Professor for engineering mathematics. I run the department's problem-solving sessions.",
     'Python, SQL, Research', 'AI, Data'),
    ('kn8trix', 'Ahsanul', 'Haque', 'kn8trix@niter.edu.bd', 'EEE',
     'Full-stack developer and campus tech volunteer. Ask me about Django or Docker.',
     'Django, Docker, React', 'Web Dev, Cloud'),
    ('NCC', 'Niter', 'Computer Club', 'ncc@gmail.com', 'CSE',
     'Official account of the NITER Computer Club. Follow us for workshops, contests and meetups.',
     'Python, React, Git', 'Clubs, Design'),
    ('admin', 'System', 'Admin', 'admin@niter.edu.bd', 'CSE',
     'Campus operations and platform announcements.',
     'Django, Docker, SQL', 'Data, Design'),
]

FORUM = [
    ('announcements', 'Welcome to the Bunk forum',
     'Say hello and tell us what you study. Share feedback and feature ideas here. Keep it kind and stay on topic.',
     'NCC', True, [
         ('student2', 'Hi everyone! CSE second year here. Glad to have a place to ask questions.'),
         ('kn8trix', 'Welcome! Feel free to post project ideas in the Project Showcase.'),
     ]),
    ('announcements', 'Mid-term exam routine published',
     'The mid-term routine for all departments is now live on the notice board. Check your room number before the first exam.',
     'admin', True, [
         ('student', 'Thanks! Will the routine also be shared on the student portal?'),
         ('admin', 'Yes, it is already uploaded to the portal under Notices.'),
         ('student3', 'Good to know. Any change for the lab sections?'),
     ]),
    ('announcements', 'Library hours extended during finals',
     'The campus library will stay open until 10 PM from next Monday through the end of finals week.',
     'admin', False, [
         ('student1', 'Great news for night study sessions.'),
         ('student2', 'Do the group rooms need booking after 8 PM?'),
     ]),
    ('study-help', 'Tips for data structures mid-term',
     'Sharing a short list of topics that appear every year: linked lists, stacks, queues, trees, hashing and complexity basics.',
     'student', False, [
         ('student2', 'Hashing and tree traversals are the most common questions. Practise at least two of each.'),
         ('dr.chen', 'Good list. Do not skip time complexity — you will lose easy marks.'),
         ('kn8trix', 'I can share my notes for AVL trees if anyone needs them.'),
     ]),
    ('study-help', 'Need help with Laplace transforms',
     'I am stuck on partial fraction steps when the denominator has repeated roots. Can someone explain with an example?',
     'student1', False, [
         ('prof.rahman', 'Start by writing the repeated factor twice. I will post a worked example in the Mathematics group notes.'),
         ('student3', 'The notes from the shared drive helped me a lot too.'),
     ]),
    ('study-help', 'Study plan for Physics 2',
     'Looking for two or three people to revise electromagnetism every evening before the mid-term.',
     'student3', False, [
         ('student', 'Count me in. How about 7 PM in the library?'),
     ]),
    ('career-discussions', 'Internship experience at a Dhaka startup',
     'I finished a three-month backend internship last summer. Happy to answer questions on the interview process and the work.',
     'kn8trix', False, [
         ('student', 'Did they ask Django specific questions or general CS?'),
         ('kn8trix', 'Mostly general CS plus one small CRUD task with Django.'),
         ('student2', 'Was there a coding test before the interview?'),
     ]),
    ('career-discussions', 'How to prepare a CV for campus placements',
     'Keep it to one page, put projects first, and list your tech stack with plain names. Avoid generic objective lines.',
     'dr.chen', False, [
         ('student1', 'Is a photo needed on the CV?'),
         ('dr.chen', 'Not required. Focus on projects and skills instead.'),
     ]),
    ('project-showcase', 'Campus Lost & Found app - feedback welcome',
     'Built a small Django app where students can post lost items and mark them as found. All code is on the club repo.',
     'student', False, [
         ('NCC', 'Nice work! Share the repo link in the club group so others can test it.'),
         ('student2', 'The search filter is useful. Add a category field next?'),
         ('kn8trix', 'Clean UI. Try adding pagination to the items list.'),
     ]),
    ('project-showcase', 'Smart attendance tracker using Django',
     'Our team made an attendance tracker that exports CSV reports for teachers. Looking for testers before the demo day.',
     'student1', False, [
         ('dr.chen', 'I can get a few students from my section to test it.'),
         ('student', 'I would like to try it too.'),
     ]),
    ('general-chat', 'Best place for tea near campus?',
     'Looking for a quiet tea stall where we can sit and revise after class. Any suggestions?',
     'student2', False, [
         ('student3', 'The stall behind the library is cheap and calm after 5 PM.'),
         ('student1', 'Second that. The owner even lets us plug in laptops.'),
     ]),
    ('general-chat', 'Programming club meetup this Friday',
     'The NITER Computer Club is hosting a short meetup this Friday at 4 PM in lab 302. Topics: Git basics and open source.',
     'NCC', False, [
         ('student', 'See you there!'),
         ('student2', 'Will there be a recording for those who cannot attend?'),
         ('NCC', 'Yes, the slides will be posted in the forum afterwards.'),
     ]),
]

GROUPS = [
    {
        'name': 'Computer Science Study Group',
        'subject': 'Programming',
        'description': 'Weekly problem solving for data structures, algorithms and programming courses. Open to all CSE and EEE students.',
        'creator': 'student',
        'members': ['student', 'student1', 'student2', 'kn8trix', 'dr.chen', 'NCC'],
        'is_public': True,
        'max_members': 25,
        'posts': [
            ('student2', 'Reminder: we meet every Tuesday at 5 PM in lab 302. This week we cover trees and heaps.'),
            ('kn8trix', 'I uploaded my AVL tree notes to the Notes tab.'),
            ('student1', 'Can we do one past mid-term question paper together this week?'),
        ],
        'notes': [
            ('student', 'Mid-term topic checklist', 'Linked lists, stacks, queues, trees, hashing, sorting and time complexity. Practise at least 3 problems per topic.', True),
            ('kn8trix', 'AVL tree rotation summary', 'Single right rotation for left-left case, single left rotation for right-right case. Double rotations fix left-right and right-left cases.', False),
        ],
    },
    {
        'name': 'Mathematics Study Group',
        'subject': 'Mathematics',
        'description': 'Calculus, linear algebra and transform practice for engineering students. We solve shared problems together before every exam.',
        'creator': 'prof.rahman',
        'members': ['prof.rahman', 'student1', 'student3', 'student2'],
        'is_public': True,
        'max_members': 20,
        'posts': [
            ('prof.rahman', 'Laplace transform worked example is up. Check the Notes tab before Wednesday.'),
            ('student3', 'The repeated roots example finally made sense. Thanks!'),
        ],
        'notes': [
            ('prof.rahman', 'Laplace transforms - repeated roots', 'For a repeated factor (s-a)^2 write A/(s-a) + B/(s-a)^2 before taking the inverse transform.', True),
            ('student1', 'Formula sheet - linear algebra', 'Determinants, inverse of a 3x3 matrix, eigenvalues and eigenvectors with two quick examples.', False),
        ],
    },
    {
        'name': 'Engineering Study Group',
        'subject': 'Engineering',
        'description': 'Shared study space for mechanics, thermodynamics and circuits. Bring one solved problem and get feedback from the group.',
        'creator': 'student3',
        'members': ['student3', 'student1', 'student', 'kn8trix'],
        'is_public': True,
        'max_members': 20,
        'posts': [
            ('student3', 'Circuit analysis session moved to Thursday evening this week.'),
            ('student', 'Can someone explain the superposition theorem with a short example?'),
            ('kn8trix', 'Sure, I will draw a small circuit and post it here.'),
        ],
        'notes': [
            ('student3', 'Thermodynamics quick revision', 'First law, isothermal vs adiabatic, work done in each process, and two short problem examples.', False),
        ],
    },
    {
        'name': 'Economics Study Group',
        'subject': 'Economics',
        'description': 'Discussion group for micro and macroeconomics topics, assignments and current affairs examples.',
        'creator': 'student2',
        'members': ['student2', 'student'],
        'is_public': True,
        'max_members': 15,
        'posts': [
            ('student2', 'Sharing a short summary of demand elasticity from last class.'),
        ],
        'notes': [
            ('student2', 'Demand elasticity summary', 'Price elasticity formula, elastic vs inelastic demand, and two examples from local market prices.', False),
        ],
    },
    {
        'name': 'Web Dev Builders',
        'subject': 'Programming',
        'description': 'Hands-on group for students building web projects. Pair programming, code review and weekly demo of progress.',
        'creator': 'kn8trix',
        'members': ['kn8trix', 'student', 'student1', 'NCC', 'student2'],
        'is_public': True,
        'max_members': 30,
        'posts': [
            ('kn8trix', 'This week we review the UI of the Campus Lost & Found app. Feedback welcome in the replies.'),
            ('student1', 'I can help with responsive layout fixes on the cards.'),
            ('student', 'Great, I will share the updated branch tonight.'),
        ],
        'notes': [
            ('kn8trix', 'Git workflow for the group project', 'One branch per feature, pull request into main, and at least one review before merge.', True),
        ],
    },
]

DMS = [
    ('student2', [
        ('student', 'Hi Fatema! Did you finish the data structures worksheet?'),
        ('student2', 'Yes, almost. I am stuck on the last hashing question.'),
        ('student', 'Same here. Want to go through it together at the library?'),
        ('student2', 'Sounds good. Meet at 4 PM near the entrance?'),
        ('student', 'Works for me. I will bring my notes.'),
    ]),
    ('kn8trix', [
        ('kn8trix', 'Hey, I saw your Lost & Found project. Nice work!'),
        ('student', 'Thanks! I still need to add pagination to the items list.'),
        ('kn8trix', 'I can show you a clean way to do it with Django Paginator.'),
        ('student', 'That would help a lot. Free tomorrow after class?'),
    ]),
    ('dr.chen', [
        ('student', 'Sir, could you review my project proposal for the club demo?'),
        ('dr.chen', 'Sure, share the document and I will add comments by Friday.'),
        ('student', 'Thank you, sending it tonight.'),
    ]),
    ('prof.rahman', [
        ('prof.rahman', 'I posted the Laplace transform example in the Mathematics group notes.'),
        ('student', 'I saw it, thank you. The repeated roots step is clear now.'),
        ('student', 'Could we also get one example with three factors?'),
        ('prof.rahman', 'Good idea. I will add one before the weekend.'),
    ]),
]


class Command(BaseCommand):
    help = 'Seed demo data for forum, profiles, study groups and direct messages.'

    @transaction.atomic
    def handle(self, *args, **options):
        now = timezone.now()

        # ---- Users + profiles ----
        users = {}
        for username, first, last, email, dept, bio, skills, interests in USERS:
            user, created = User.objects.get_or_create(
                username=username,
                defaults={'first_name': first, 'last_name': last, 'email': email},
            )
            if created:
                user.set_password('student123' if username.startswith('student') else 'admin123')
            # Fill names only when empty so existing accounts keep their names.
            changed = False
            if not user.first_name and first:
                user.first_name = first
                changed = True
            if not user.last_name and last:
                user.last_name = last
                changed = True
            if not user.email and email:
                user.email = email
                changed = True
            if changed or created:
                user.save()
            profile, _ = StudentProfile.objects.get_or_create(
                user=user,
                defaults={
                    'student_id': f'DEMO-{user.pk}',
                    'department': dept,
                },
            )
            profile.bio = bio
            profile.skills = skills
            profile.interests = interests
            profile.save()
            users[username] = user

        # ---- Forum ----
        ForumThread.objects.all().delete()
        ForumPost.objects.all().delete()
        categories = {}
        for slug, name, desc in [
            ('announcements', 'Announcements', 'Official notices and updates from the campus team.'),
            ('study-help', 'Study Help', 'Ask questions and share notes with classmates.'),
            ('career-discussions', 'Career Discussions', 'Internships, CV tips and job preparation.'),
            ('project-showcase', 'Project Showcase', 'Show your projects and get feedback.'),
            ('general-chat', 'General Chat', 'Campus life and casual discussion.'),
        ]:
            cat, _ = ForumCategory.objects.get_or_create(
                slug=slug,
                defaults={'name': name, 'description': desc, 'is_active': True},
            )
            cat.name = name
            cat.description = desc
            cat.is_active = True
            cat.save()
            categories[slug] = cat
        order = 1
        for cat in categories.values():
            cat.order = order
            cat.save()
            order += 1

        base = now - timedelta(days=6)
        for ci, (cat_slug, subject, message, author, pinned, replies) in enumerate(FORUM):
            thread = ForumThread.objects.create(
                subject=subject,
                message=message,
                created_by=users[author],
                category=categories[cat_slug],
                is_pinned=pinned,
            )
            created = base + timedelta(hours=ci * 4)
            ForumThread.objects.filter(pk=thread.pk).update(
                created_at=created, updated_at=created, first_post_created_at=created,
            )
            last = created
            for ri, (r_author, r_text) in enumerate(replies):
                post = ForumPost.objects.create(
                    thread=thread,
                    author=users[r_author],
                    message=r_text,
                )
                last = created + timedelta(hours=ri + 1)
                ForumPost.objects.filter(pk=post.pk).update(created_at=last, updated_at=last)
            ForumThread.objects.filter(pk=thread.pk).update(updated_at=last)

        # ---- Study groups ----
        StudyGroup.objects.all().delete()
        for gi, data in enumerate(GROUPS):
            group = StudyGroup.objects.create(
                name=data['name'],
                slug=slugify(data['name']),
                description=data['description'],
                subject=data['subject'],
                creator=users[data['creator']],
                is_public=data['is_public'],
                max_members=data['max_members'],
            )
            gtime = now - timedelta(days=5 - gi)
            StudyGroup.objects.filter(pk=group.pk).update(created_at=gtime, updated_at=gtime)
            for member_name in data['members']:
                member = users[member_name]
                group.members.add(member)
                StudyGroupMembership.objects.create(
                    user=member,
                    group=group,
                    role=(
                        StudyGroupMembership.RoleChoices.ADMIN
                        if member_name == data['creator']
                        else StudyGroupMembership.RoleChoices.MEMBER
                    ),
                )
            for pi, (p_author, p_text) in enumerate(data['posts']):
                post = StudyGroupPost.objects.create(
                    group=group, author=users[p_author], message=p_text,
                )
                ptime = now - timedelta(days=4 - gi, hours=pi * 3)
                StudyGroupPost.objects.filter(pk=post.pk).update(created_at=ptime, updated_at=ptime)
            for ni, (n_author, n_title, n_content, n_pinned) in enumerate(data['notes']):
                note = StudyGroupNote.objects.create(
                    group=group, author=users[n_author], title=n_title,
                    content=n_content, is_pinned=n_pinned,
                )
                ntime = now - timedelta(days=3 - gi, hours=ni * 2)
                StudyGroupNote.objects.filter(pk=note.pk).update(created_at=ntime, updated_at=ntime)

        # ---- Direct messages ----
        DMThread.objects.all().delete()
        for di, (other_name, messages) in enumerate(DMS):
            other = users[other_name]
            thread = DMThread.objects.create(is_active=True)
            thread.participants.add(users['student'], other)
            start = now - timedelta(days=4 - di)
            for mi, (sender_name, text) in enumerate(messages):
                msg = DirectMessage.objects.create(
                    thread=thread,
                    sender=users[sender_name],
                    recipient=other if sender_name == 'student' else users['student'],
                    content=text,
                    is_read_by_recipient=True,
                )
                mtime = start + timedelta(hours=mi)
                DirectMessage.objects.filter(pk=msg.pk).update(created_at=mtime)
            DMThread.objects.filter(pk=thread.pk).update(last_message_at=start + timedelta(hours=len(messages)))

        self.stdout.write(self.style.SUCCESS(
            f'Seeded {ForumThread.objects.count()} forum threads, '
            f'{StudyGroup.objects.count()} study groups, '
            f'{DMThread.objects.count()} DM threads.'
        ))

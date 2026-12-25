from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from core.models import StudentProfile
from social.models import (
    ForumCategory,
    ForumPost,
    ForumThread,
    StudyGroup,
    StudyGroupMembership,
)


PEOPLE = (
    ('community_ayesha', 'Ayesha', 'Rahman', 'CSE',
     'CSE student who enjoys building useful tools for campus life.',
     'Python, Django, UI design', 'web development, reading'),
    ('community_tanvir', 'Tanvir', 'Hossain', 'CSE',
     'Competitive programming learner and regular at the campus lab.',
     'C++, algorithms', 'problem solving, football'),
    ('community_nabila', 'Nabila', 'Sultana', 'TEX',
     'Textile engineering student interested in sustainable production.',
     'textile testing, Excel', 'sustainability, photography'),
    ('community_rafi', 'Rafi', 'Uddin', 'EEE',
     'EEE student exploring embedded systems and robotics.',
     'Arduino, circuit design', 'robotics, cycling'),
    ('community_samira', 'Samira', 'Islam', 'IPE',
     'Enjoys making study plans and sharing practical exam tips.',
     'operations research, presentation', 'debate, calligraphy'),
    ('community_fahim', 'Fahim', 'Karim', 'CSE',
     'Second-year student learning backend development one project at a time.',
     'JavaScript, Git', 'open source, cricket'),
    ('community_mehjabin', 'Mehjabin', 'Akter', 'FDAE',
     'Fashion design student collecting ideas from everyday campus life.',
     'illustration, pattern making', 'sketching, films'),
    ('community_sakib', 'Sakib', 'Mahmud', 'TEX',
     'Textile student curious about data, factories, and better workflows.',
     'Python, textile processes', 'data visualization, hiking'),
    ('community_lamia', 'Lamia', 'Chowdhury', 'EEE',
     'Likes peer study sessions and clear explanations of difficult topics.',
     'mathematics, MATLAB', 'music, volunteering'),
    ('community_emon', 'Emon', 'Sarker', 'CSE',
     'Building small apps and looking for collaborators around campus.',
     'React, REST APIs', 'board games, photography'),
    ('community_tasnim', 'Tasnim', 'Jahan', 'IPE',
     'Interested in student wellbeing, productivity, and campus events.',
     'research, spreadsheets', 'badminton, journaling'),
    ('community_arif', 'Arif', 'Hasan', 'FDAE',
     'Design student who enjoys helping organize creative meetups.',
     'Figma, visual design', 'illustration, music'),
)


CATEGORIES = (
    ('Campus Life', 'campus-life',
     'Everyday campus updates, events, transport, and student experiences.'),
    ('Academics', 'academics',
     'Coursework, exam preparation, labs, and helpful academic resources.'),
    ('Technology & Innovation', 'technology-innovation',
     'Technology projects, gadgets, research ideas, and campus innovation.'),
    ('Programming', 'programming',
     'Coding questions, practice sessions, projects, and open-source learning.'),
    ('Career & Internships', 'career-internships',
     'Internships, portfolios, career preparation, and professional advice.'),
    ('Arts & Hobbies', 'arts-hobbies',
     'Creative work, sports, photography, books, and student hobbies.'),
    ('Food & Hangouts', 'food-hangouts',
     'Canteen finds, affordable meals, and places to meet near campus.'),
    ('Student Helpdesk', 'student-helpdesk',
     'Practical questions about student services and finding campus support.'),
)


# Each discussion stores category slug, author, subject, opening post, age in
# days, last-activity age in hours, and its existing-model flat replies.
DISCUSSIONS = (
    ('campus-life', 'community_tasnim',
     'What small change would make campus days easier?',
     'Between classes, many of us lose time finding a quiet seat, a working plug, or the right office. What practical change would help the most? I would love to collect suggestions we can take to the student reps.',
     74, 8, (
         ('community_ayesha', 'A clear weekly room-and-lab availability board would save a lot of wandering.'),
         ('community_samira', 'More shaded seating near the main building would help during the hot months.'),
         ('community_arif', 'A shared list of office hours and contact points would make routine questions easier.'),
     )),
    ('academics', 'community_samira',
     'How are you planning revision before midterms?',
     'I am trying shorter daily sessions instead of keeping everything for the last week. For theory-heavy courses I make one-page summaries, then solve questions with a friend. What has worked for your department?',
     52, 5, (
         ('community_lamia', 'Past questions help me spot which derivations I still need to practise.'),
         ('community_nabila', 'We made a shared timetable for our section and kept one evening free for lab reports.'),
         ('community_tanvir', 'Pomodoro sessions at the library work well for me, especially when phones are away.'),
     )),
    ('technology-innovation', 'community_rafi',
     'Anyone interested in a low-cost campus air-quality project?',
     'A few of us are reading about particulate sensors and microcontrollers. We could start with a simple prototype and compare readings around busy roads and indoor labs. Looking for people who enjoy electronics or data analysis.',
     31, 2, (
         ('community_sakib', 'I can help clean and visualize the readings once you have a sensor picked.'),
         ('community_emon', 'Happy to build a small dashboard for the prototype if you share the data format.'),
         ('community_ayesha', 'Please post a parts list when you have one; I would like to join the first session.'),
     )),
    ('programming', 'community_tanvir',
     'Weekly beginner-friendly problem-solving circle?',
     'Would anyone join a one-hour session to solve two problems together? The goal is to explain approaches out loud, not race for a leaderboard. We can start with arrays and strings in C++ or Python.',
     18, 1, (
         ('community_fahim', 'Count me in. A relaxed session would help people who are nervous about contests.'),
         ('community_ayesha', 'Could we keep a short notes doc with the idea behind each solution?'),
         ('community_emon', 'Thursday after the last lab might work for our section.'),
         ('community_tanvir', 'Thursday sounds good. I can bring a couple of easy starter problems.'),
     )),
    ('career-internships', 'community_fahim',
     'What should a first-year put in a small project portfolio?',
     'I have only class assignments so far, but I want to build a portfolio gradually. Is it better to polish one useful project or show several small experiments? Examples from students who started early would be helpful.',
     13, 4, (
         ('community_ayesha', 'A simple project with a clear README and screenshots is a strong start.'),
         ('community_emon', 'Show what problem it solves and what you learned; it does not need a huge feature list.'),
         ('community_tasnim', 'Keep the code in a public repo only if it has no private class materials or credentials.'),
     )),
    ('arts-hobbies', 'community_mehjabin',
     'Let us start a casual sketch-and-photo walk',
     'A few of us were thinking about taking an afternoon walk around campus and making quick sketches or photos of everyday details. No experience needed. We can share the work afterwards and keep it friendly.',
     9, 9, (
         ('community_arif', 'I can bring a few spare pencils and meet near the library entrance.'),
         ('community_nabila', 'Golden hour would be lovely for photos. Saturday afternoon works for me.'),
     )),
    ('food-hangouts', 'community_nabila',
     'Affordable lunch ideas near campus?',
     'When the canteen menu is not a fit, where do you find a filling lunch without spending too much? Please share current prices if you know them so new students can plan their week.',
     7, 3, (
         ('community_sakib', 'The rice-and-vegetable plate by the east gate is still good value before 2 pm.'),
         ('community_lamia', 'I usually bring fruit from home and buy tea on campus; it keeps my costs predictable.'),
         ('community_tasnim', 'The small shop beside the bus stop has fresh khichuri some days, but it sells out early.'),
     )),
    ('student-helpdesk', 'community_lamia',
     'Where can we ask about updating student contact details?',
     'A classmate changed their phone number and is unsure which office handles the official student record. Is there a current process or form? Please point us to an official channel if you know one.',
     5, 6, (
         ('community_samira', 'The academic office gave our batch a form last term; it is best to confirm at the desk first.'),
         ('community_tasnim', 'I will ask the student rep for the current office hours and update this thread.'),
     )),
    ('campus-life', 'community_emon',
     'Ideas for welcoming students who joined mid-semester',
     'A couple of students joined our section recently and are still figuring out room numbers and routines. What helped you feel included when you were new? We could make a small orientation checklist.',
     4, 10, (
         ('community_samira', 'A class buddy for the first week made a big difference for me.'),
         ('community_rafi', 'A pinned map of labs and common student-service offices would be useful.'),
     )),
    ('academics', 'community_nabila',
     'Textile lab report: how do you keep calculations organized?',
     'I tend to lose track of units when I move from raw readings to the final table. Do you use a spreadsheet template or write every step in the lab notebook first? I want a method that is easy to check later.',
     3, 7, (
         ('community_sakib', 'I keep units in the column headings and add a separate column for converted values.'),
         ('community_lamia', 'Writing one worked example in the notebook helps me catch formula mistakes.'),
     )),
    ('technology-innovation', 'community_sakib',
     'Can we reuse old electronics for a repair workshop?',
     'Before buying parts for small projects, I wondered if students have safe, working components from old keyboards, chargers, or toys. A supervised sorting and repair afternoon might be fun. Nothing mains-powered unless a lab supervisor approves it.',
     2, 5, (
         ('community_rafi', 'Good idea. We should ask the lab instructor about safe handling and what can be reused.'),
         ('community_ayesha', 'I have spare USB cables and a few switches that could be tested first.'),
     )),
    ('programming', 'community_ayesha',
     'Django study session: forms, validation, and useful errors',
     'I am putting together a tiny practice app to understand Django forms better. Would anyone like to pair on validation and showing helpful messages? We can keep it local and use fictional data.',
     2, 1, (
         ('community_fahim', 'I would join. I always forget when to use clean_field versus form-wide clean.'),
         ('community_emon', 'Can we include tests for invalid input? I want more practice with the test client.'),
         ('community_ayesha', 'Definitely. Let us bring one example each and compare the error messages.'),
     )),
    ('career-internships', 'community_tasnim',
     'Preparing for a first internship interview without overthinking',
     'I am helping a friend prepare for a local software internship interview. Beyond revising fundamentals, what is a good way to practise explaining a project clearly in a few minutes?',
     1, 18, (
         ('community_fahim', 'Explain the problem, your contribution, one trade-off, and what you would improve next.'),
         ('community_ayesha', 'A mock interview with a classmate helped me more than memorizing answers.'),
     )),
    ('arts-hobbies', 'community_arif',
     'Student music and poetry evening: what format would feel welcoming?',
     'We are considering a short open-mic evening where people can share a poem, acoustic song, or original writing. Would a sign-up sheet and a five-minute limit help first-timers feel comfortable?',
     1, 12, (
         ('community_mehjabin', 'An optional group performance could make it less intimidating for new people.'),
         ('community_lamia', 'Please leave a few minutes between acts and make recording opt-in.'),
     )),
    ('food-hangouts', 'community_samira',
     'Best place for a quiet tea and group assignment near campus?',
     'Our project group needs somewhere we can talk quietly for an hour and split a small bill. We do not need anything fancy, just a place that is reachable after class.',
     1, 8, (
         ('community_nabila', 'The tea stall near the north gate is calm before the evening rush.'),
         ('community_sakib', 'If you need a table, the library common area is better than the busy food stalls.'),
     )),
    ('student-helpdesk', 'community_rafi',
     'Lost-and-found: blue calculator pouch after the afternoon lab',
     'A blue zip pouch with a scientific calculator was left on the electronics lab bench after the 3 pm session. I handed it to the lab assistant. Please ask there and describe the calculator before collecting it.',
     0, 5, (
         ('community_lamia', 'Thanks for handing it in instead of leaving it on the bench.'),
         ('community_tanvir', 'I will let the afternoon section know to check with the lab assistant.'),
     )),
    ('campus-life', 'community_nabila',
     'Rainy-day commute tips for the bus stop',
     'The walk to the stop gets slippery after a heavy shower. Which route or timing has worked best for avoiding the worst crowd? Please share practical tips and check official transport updates for schedule changes.',
     0, 3, (
         ('community_tasnim', 'Leaving with a little buffer helps; the footpath by the main gate drains better.'),
         ('community_samira', 'A small umbrella and a waterproof folder have saved my notes more than once.'),
     )),
    ('academics', 'community_tanvir',
     'Looking for a calm revision plan for the upcoming math quiz',
     'I have a quiz next week on differential equations and keep jumping between topics. Could someone suggest a sensible order for revising concepts and then practising problems?',
     0, 2, (
         ('community_lamia', 'Start with the worked examples from class, then do a few mixed problems without notes.'),
         ('community_samira', 'We can do a short revision session after the Wednesday lecture if that helps.'),
     )),
    ('technology-innovation', 'community_emon',
     'Small campus app ideas that are actually useful',
     'Our project group wants to build something small for students instead of another generic to-do app. What repetitive campus task would you like to make easier? We are collecting ideas before choosing a scope.',
     0, 1, (
         ('community_ayesha', 'A searchable directory of office hours and service contacts would be genuinely useful.'),
         ('community_fahim', 'Room and lab availability could help, as long as the information stays current.'),
         ('community_rafi', 'Maybe start with one department and ask staff how updates could be maintained.'),
     )),
    ('programming', 'community_fahim',
     'Git question: clean way to collaborate on a class project',
     'Our group keeps editing the same files and ending up with confusing merges. How do you divide work and review changes when everyone is still learning Git?',
     0, 1, (
         ('community_ayesha', 'Agree on small branches and ask one teammate to review before merging.'),
         ('community_tanvir', 'A short README with setup steps saves time when someone clones the project.'),
     )),
    ('career-internships', 'community_sakib',
     'Where do you find credible local internship announcements?',
     'I see opportunities shared in many groups, but some posts are old or unclear about the company. What sources do you trust, and how do you check whether an opening is still active?',
     0, 0, (
         ('community_tasnim', 'Check the company career page and confirm the date before sharing personal details.'),
         ('community_fahim', 'University alumni and department notices have been useful starting points for me.'),
     )),
    ('arts-hobbies', 'community_mehjabin',
     'Photo prompt for this week: patterns around our campus',
     'For anyone who enjoys photography, let us look for repeating patterns in tiles, windows, leaves, or fabrics. Share one image and a sentence about where you found it. Please avoid photographing people without permission.',
     0, 0, (
         ('community_arif', 'I found a great repeating shadow pattern near the stairwell this morning.'),
         ('community_nabila', 'The old brick wall by the workshop has some lovely textures after rain.'),
     )),
    ('food-hangouts', 'community_lamia',
     'Does anyone want to organize a bring-your-own-snack study break?',
     'A short study break can be easier on everyone’s budget if we each bring something small from home. We could meet in the common area after class, keep it tidy, and share allergy information clearly.',
     0, 0, (
         ('community_samira', 'I like this. A simple sign-up list would stop us all bringing the same thing.'),
         ('community_tasnim', 'Let us check the room rules and clean up before we leave.'),
     )),
    ('student-helpdesk', 'community_ayesha',
     'Which office handles a correction to a course registration?',
     'A student in our batch noticed a course code mismatch in their registration record. They are checking with the academic office, but does anyone know what documents are usually useful to bring? Please rely on the office for the final instructions.',
     0, 0, (
         ('community_samira', 'A copy of the registration confirmation and student ID should help them explain the issue.'),
         ('community_tasnim', 'The department office can usually point them to the correct academic section.'),
     )),
    ('campus-life', 'community_rafi',
     'Who is joining the inter-department badminton evening?',
     'A few friends are hoping to book a court for a relaxed doubles evening next week. Beginners welcome; we can rotate teams and bring spare rackets if people confirm early.',
     0, 0, (
         ('community_lamia', 'I am in, and I can bring an extra racket.'),
         ('community_emon', 'Count me in for doubles after the last class.'),
     )),
    ('academics', 'community_nabila',
     'Sharing a study checklist for the textile testing practical',
     'I made a checklist from our lab instructions for preparing samples, recording conditions, and checking units. Please compare it with the official handout before relying on it, and let me know if anything is unclear.',
     0, 0, (
         ('community_sakib', 'Including the conditioning time beside each test would make it easier to follow.'),
         ('community_samira', 'Thanks for sharing. I will check it against the handout before our lab.'),
     )),
)


STUDY_GROUPS = (
    ('CSE Midterm Revision Circle', 'cse-midterm-revision',
     'Weekly peer sessions for reviewing core CSE topics, comparing class notes, and working through practice questions together.',
     'Computer Science', 'community_samira',
     ('community_ayesha', 'community_tanvir', 'community_fahim', 'community_emon', 'community_lamia')),
    ('Python Projects for Beginners', 'python-projects-beginners',
     'A friendly project group for learning Python through small, practical tools. Members share progress, review code, and help one another get unstuck.',
     'Programming', 'community_ayesha',
     ('community_fahim', 'community_emon', 'community_sakib', 'community_tanvir')),
    ('EEE Circuits and Lab Prep', 'eee-circuits-lab-prep',
     'A peer group for revising circuit fundamentals, preparing for lab sessions, and keeping calculations and units easy to check.',
     'Electrical Engineering', 'community_rafi',
     ('community_lamia', 'community_tanvir', 'community_sakib')),
    ('Textile Sustainability Reading Group', 'textile-sustainability-reading',
     'Students discuss practical research and local examples related to responsible materials, textile processes, and waste reduction.',
     'Textile Engineering', 'community_nabila',
     ('community_sakib', 'community_samira', 'community_tasnim')),
    ('Internship Portfolio Peer Review', 'internship-portfolio-peer-review',
     'A supportive group for improving project write-ups, CVs, and interview explanations before applying for internships.',
     'Career Development', 'community_fahim',
     ('community_ayesha', 'community_tasnim', 'community_emon', 'community_arif')),
    ('Campus Sketch & Photo Club', 'campus-sketch-photo',
     'Casual creative meetups for sketching, photography, and sharing small projects inspired by student life.',
     'Arts & Hobbies', 'community_mehjabin',
     ('community_arif', 'community_nabila', 'community_lamia', 'community_emon')),
)


class Command(BaseCommand):
    help = 'Add fictional Community and study-group data for local development.'

    @transaction.atomic
    def handle(self, *args, **options):
        User = get_user_model()
        users = {}
        profiles_created = 0
        for index, person in enumerate(PEOPLE, start=1):
            username, first_name, last_name, department, bio, skills, interests = person
            user, _ = User.objects.get_or_create(
                username=username,
                defaults={
                    'first_name': first_name,
                    'last_name': last_name,
                    'email': f'{username}@example.test',
                },
            )
            _, created = StudentProfile.objects.get_or_create(
                user=user,
                defaults={
                    'student_id': f'DEMO-2026-{index:03d}',
                    'department': department,
                    'bio': bio,
                    'skills': skills,
                    'interests': interests,
                },
            )
            profiles_created += int(created)
            users[username] = user

        categories = {}
        for order, (name, slug, description) in enumerate(CATEGORIES, start=1):
            category, _ = ForumCategory.objects.get_or_create(
                slug=slug,
                defaults={
                    'name': name,
                    'description': description,
                    'order': order,
                    'is_active': True,
                },
            )
            categories[slug] = category

        now = timezone.now()
        discussions_created = 0
        comments_created = 0
        for (
            category_slug, author_name, subject, message, age_days,
            activity_hours_ago, comments,
        ) in DISCUSSIONS:
            author = users[author_name]
            thread, created = ForumThread.objects.get_or_create(
                category=categories[category_slug],
                created_by=author,
                subject=subject,
                defaults={'message': message},
            )
            discussions_created += int(created)
            created_at = now - timedelta(days=age_days)
            updated_at = max(
                created_at,
                now - timedelta(hours=activity_hours_ago),
            )
            ForumThread.objects.filter(pk=thread.pk).update(
                created_at=created_at,
                first_post_created_at=created_at,
                updated_at=updated_at,
            )

            for comment_index, (comment_author, comment_message) in enumerate(comments):
                comment, created = ForumPost.objects.get_or_create(
                    thread=thread,
                    author=users[comment_author],
                    message=comment_message,
                )
                comments_created += int(created)
                comment_at = updated_at - timedelta(minutes=len(comments) - comment_index)
                ForumPost.objects.filter(pk=comment.pk).update(
                    created_at=max(created_at, comment_at),
                    updated_at=max(created_at, comment_at),
                )

        groups_created = 0
        memberships_created = 0
        for name, slug, description, subject, creator_name, member_names in STUDY_GROUPS:
            group, created = StudyGroup.objects.get_or_create(
                slug=slug,
                defaults={
                    'name': name,
                    'description': description,
                    'subject': subject,
                    'creator': users[creator_name],
                    'is_public': True,
                    'max_members': 25,
                },
            )
            groups_created += int(created)
            for member_name in dict.fromkeys((creator_name, *member_names)):
                member = users[member_name]
                _, created = StudyGroupMembership.objects.get_or_create(
                    user=member,
                    group=group,
                    defaults={
                        'role': (
                            StudyGroupMembership.RoleChoices.ADMIN
                            if member_name == creator_name
                            else StudyGroupMembership.RoleChoices.MEMBER
                        ),
                    },
                )
                memberships_created += int(created)
                group.members.add(member)

        self.stdout.write(self.style.SUCCESS(
            'Community demo data ready: '
            f'{len(CATEGORIES)} categories, {len(DISCUSSIONS)} discussions '
            f'({discussions_created} new), {comments_created} new replies, '
            f'{len(STUDY_GROUPS)} study groups ({groups_created} new), '
            f'{profiles_created} profiles and {memberships_created} memberships added.'
        ))

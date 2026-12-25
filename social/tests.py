from django.test import TestCase


class SeedCommunityDemoDataTests(TestCase):
    def test_command_is_idempotent_and_preserves_existing_data(self):
        from django.contrib.auth import get_user_model
        from django.core.management import call_command

        from social.models import ForumCategory, ForumPost, ForumThread, StudyGroup

        existing_category = ForumCategory.objects.create(
            name='Existing local category',
            slug='existing-local-category',
        )
        existing_user = get_user_model().objects.create_user(
            username='existing_local_user',
        )
        existing_thread = ForumThread.objects.create(
            category=existing_category,
            created_by=existing_user,
            subject='Existing discussion',
            message='Keep this local discussion.',
        )

        call_command('seed_community_demo', verbosity=0)
        first_counts = (
            ForumCategory.objects.count(),
            ForumThread.objects.count(),
            ForumPost.objects.count(),
            StudyGroup.objects.count(),
            get_user_model().objects.count(),
        )
        call_command('seed_community_demo', verbosity=0)
        second_counts = (
            ForumCategory.objects.count(),
            ForumThread.objects.count(),
            ForumPost.objects.count(),
            StudyGroup.objects.count(),
            get_user_model().objects.count(),
        )

        self.assertEqual(first_counts, second_counts)
        self.assertEqual(ForumCategory.objects.count(), 9)
        self.assertEqual(ForumThread.objects.count(), 27)
        self.assertGreaterEqual(ForumPost.objects.count(), 50)
        self.assertEqual(StudyGroup.objects.count(), 6)
        self.assertTrue(ForumThread.objects.filter(pk=existing_thread.pk).exists())
        self.assertTrue(ForumCategory.objects.filter(pk=existing_category.pk).exists())

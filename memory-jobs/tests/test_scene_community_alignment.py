"""Regression cases for the develop inactive-user fix in migrated tasks."""

import unittest
from contextlib import contextmanager
from unittest.mock import Mock, call
from uuid import UUID

from src.application.scene_community.run import RunSceneCommunityIncrementalUseCase
from src.application.scene_community.scan import ScanSceneCommunityPendingUseCase
from src.infrastructure.persistence.postgres.scene_community_config import (
    SqlAlchemySceneCommunityConfiguration,
)

USER = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"
THIRD = "00000000-0000-0000-0000-000000000003"


class SceneCommunityAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.configuration = Mock()
        self.configuration.resolve_owner.side_effect = lambda user: user
        self.locks = Mock()
        self.storage = Mock()
        self.publisher = Mock()
        self.models = Mock()
        self.display = Mock()
        self.resources = Mock()

    def incremental(self):
        return RunSceneCommunityIncrementalUseCase(
            configuration=self.configuration,
            locks=self.locks,
            storage=self.storage,
            publisher=self.publisher,
            models=self.models,
            display=self.display,
            resources=self.resources,
        )

    def scan(self):
        return ScanSceneCommunityPendingUseCase(
            configuration=self.configuration,
            locks=self.locks,
            storage=self.storage,
            publisher=self.publisher,
        )

    def test_missing_owner_skips_and_releases_lock_without_side_effects(self):
        self.configuration.load.return_value = None
        result = self.incremental().execute(USER).data
        self.assertEqual(
            result,
            {
                "status": "skipped",
                "reason": "inactive_or_missing_end_user",
                "dispatch_next": False,
            },
        )
        self.locks.user_write.return_value.release.assert_called_once()
        for dependency in (self.models, self.storage, self.publisher, self.display):
            self.assertEqual(dependency.mock_calls, [])

    def test_config_errors_remain_failures(self):
        self.configuration.load.side_effect = ValueError("missing model")
        with self.assertRaisesRegex(ValueError, "missing model"):
            self.incremental().execute(USER)
        self.locks.user_write.return_value.release.assert_called_once()

    def test_rechecks_owner_and_loads_under_final_lock(self):
        self.configuration.resolve_owner.side_effect = [USER, OTHER, OTHER, OTHER]
        first, second = Mock(), Mock()
        self.locks.user_write.side_effect = [first, second]
        self.configuration.load.return_value = None
        self.incremental().execute(USER)
        self.assertEqual(self.locks.user_write.call_args_list, [call(USER), call(OTHER)])
        first.release.assert_called_once()
        second.release.assert_called_once()
        self.configuration.load.assert_called_once_with(OTHER)

    def test_scan_filters_invalid_and_inactive_and_keeps_original_cursor(self):
        self.storage.list_pending_user_ids.side_effect = [[USER, OTHER, "invalid"], [THIRD], []]
        self.configuration.filter_existing_ids.side_effect = [{USER}, {THIRD}]
        result = self.scan().execute()
        self.assertEqual(
            (
                result.pages,
                result.candidates,
                result.skipped,
                result.dispatched,
                result.dispatch_failed,
            ),
            (2, 4, 2, 2, 0),
        )
        self.assertEqual(
            self.storage.list_pending_user_ids.call_args_list,
            [call(""), call("invalid"), call(THIRD)],
        )
        self.assertEqual(
            self.configuration.filter_existing_ids.call_args_list,
            [call([UUID(USER), UUID(OTHER)]), call([UUID(THIRD)])],
        )
        self.assertEqual(
            [
                c.kwargs["end_user_id"]
                for c in self.publisher.publish_scene_community.call_args_list
            ],
            [USER, THIRD],
        )
        self.locks.pending_scan.return_value.release.assert_called_once()

    def test_scan_advances_after_fully_filtered_page(self):
        self.storage.list_pending_user_ids.side_effect = [[OTHER, "invalid"], [USER], []]
        self.configuration.filter_existing_ids.side_effect = [set(), {USER}]
        result = self.scan().execute()
        self.assertEqual((result.skipped, result.dispatched), (2, 1))
        self.assertEqual(
            self.storage.list_pending_user_ids.call_args_list,
            [call(""), call("invalid"), call(USER)],
        )

    def test_dispatch_failure_does_not_stop_other_users(self):
        self.storage.list_pending_user_ids.side_effect = [[USER, OTHER], []]
        self.configuration.filter_existing_ids.return_value = {USER, OTHER}
        self.publisher.publish_scene_community.side_effect = [RuntimeError("broker"), "task"]
        result = self.scan().execute()
        self.assertEqual((result.skipped, result.dispatched, result.dispatch_failed), (0, 1, 1))

    def test_held_scan_lock_does_not_query(self):
        self.locks.pending_scan.return_value.acquire.return_value = False
        result = self.scan().execute()
        self.assertTrue(result.skipped_due_to_lock)
        self.assertEqual(result.skipped, 0)
        self.assertEqual(self.storage.mock_calls, [])
        self.assertEqual(self.configuration.mock_calls, [])

    def test_configuration_does_not_follow_merge_after_locking(self):
        session = Mock()
        session.scalar.return_value = None

        @contextmanager
        def session_scope():
            yield session

        postgres = Mock()
        postgres.session = session_scope
        configuration = SqlAlchemySceneCommunityConfiguration(postgres, Mock())
        self.assertIsNone(configuration.load(USER))
        # Only the final owner's active-user lookup; no fallback merge/config query.
        self.assertEqual(session.scalar.call_count, 1)


if __name__ == "__main__":
    unittest.main()

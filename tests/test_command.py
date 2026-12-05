from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from treefort.command import Arg, BaseCommand, Command, Completion, command


class BaseCommandTestCase(TestCase):
    def test_requires_runtime__defaults_to_true(self):
        self.assertIs(True, BaseCommand._requires_runtime)

    def test_aliases__defaults_to_no_aliases(self):
        self.assertEqual((), BaseCommand._aliases)

    def test_init__accepts_no_runtime(self):
        self.assertIsInstance(BaseCommand(), BaseCommand)

    def test_init__accepts_an_explicit_none_runtime(self):
        self.assertIsInstance(BaseCommand(None), BaseCommand)


class CommandTestCase(TestCase):
    def setUp(self):
        self.config = SimpleNamespace(update=Mock())
        self.context = SimpleNamespace(
            get_config=Mock(return_value=self.config),
            set_config=Mock(),
            request_cd=Mock(return_value=True),
        )
        self.command = Command(SimpleNamespace(context=self.context))

    def test_navigate_to_worktree__records_the_worktree_being_left(self):
        accepted = self.command._navigate_to_worktree("feat-2", Path("/repo/feat-2"), "feat-1")

        self.assertTrue(accepted)
        self.config.update.assert_called_once_with(last_worktree="feat-1")
        self.context.set_config.assert_called_once_with(self.config)
        self.context.request_cd.assert_called_once_with(Path("/repo/feat-2"))

    def test_navigate_to_worktree__records_the_worktree_being_left_for_an_unnamed_target(self):
        accepted = self.command._navigate_to_worktree(None, Path("/repo"), "feat-1")

        self.assertTrue(accepted)
        self.config.update.assert_called_once_with(last_worktree="feat-1")
        self.context.set_config.assert_called_once_with(self.config)
        self.context.request_cd.assert_called_once_with(Path("/repo"))

    def test_navigate_to_worktree__skips_recording_when_reentering_the_same_worktree(self):
        self.command._navigate_to_worktree("feat-1", Path("/repo/feat-1"), "feat-1")

        self.config.update.assert_not_called()
        self.context.set_config.assert_not_called()

    def test_navigate_to_worktree__skips_recording_when_invoked_outside_a_worktree(self):
        self.command._navigate_to_worktree("feat-1", Path("/repo/feat-1"), None)

        self.config.update.assert_not_called()
        self.context.set_config.assert_not_called()


class CommandDecoratorTestCase(TestCase):
    def test_sets_the_name_and_aliases(self):
        @command("remove", aliases=("rm",))
        class SampleCommand(Command):
            pass

        self.assertEqual("remove", SampleCommand._name)
        self.assertEqual(["rm"], SampleCommand._aliases)

    def test_defaults_to_no_aliases(self):
        @command("prune")
        class SampleCommand(Command):
            pass

        self.assertEqual([], SampleCommand._aliases)

    def test_accepts_a_list_of_aliases(self):
        @command("checkout", aliases=["co"])
        class SampleCommand(Command):
            pass

        self.assertEqual(["co"], SampleCommand._aliases)

    def test_copies_the_alias_list(self):
        aliases = ["co"]

        @command("checkout", aliases=aliases)
        class SampleCommand(Command):
            pass

        aliases.append("chk")

        self.assertEqual(["co"], SampleCommand._aliases)

    def test_gives_each_decorated_class_its_own_alias_list(self):
        @command("remove", aliases=("rm",))
        class FirstCommand(Command):
            pass

        @command("prune")
        class SecondCommand(Command):
            pass

        self.assertIsNot(FirstCommand._aliases, SecondCommand._aliases)

    def test_returns_the_decorated_class(self):
        class SampleCommand(Command):
            pass

        self.assertIs(SampleCommand, command("sample")(SampleCommand))


class ArgTestCase(TestCase):
    def test_defaults_to_no_short_flag_or_completion(self):
        arg = Arg()

        self.assertIsNone(arg.short)
        self.assertIs(Completion.NONE, arg.complete)

    def test_is_immutable(self):
        with self.assertRaises(FrozenInstanceError):
            Arg().short = "-f"


class CompletionTestCase(TestCase):
    def test_str__returns_the_provider_name(self):
        self.assertEqual("worktree", str(Completion.WORKTREE))

    def test_str__agrees_with_format(self):
        self.assertEqual(str(Completion.WORKTREE_SWITCH), f"{Completion.WORKTREE_SWITCH}")

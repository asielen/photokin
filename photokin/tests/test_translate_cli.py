"""``--translate`` as the CLI carries it: config, plan, settings dump and refusals.

The analysis stream is mocked throughout, so no model is called and nothing is
written outside a temporary directory.
"""
from __future__ import annotations

import json
import os
import unittest
from unittest.mock import Mock, patch

from photokin import cli, utils
from photokin.tests.test_cli_preflight import _CliTestCase

_PLAN_ROW = "into en, one extra text-only model call per group with text"


class _TranslateTestCase(_CliTestCase):
    """Run the CLI with the analysis stream replaced by a mock."""

    def run_with_stream(self, argv: list[str]) -> tuple[int | None, str, str, Mock]:
        """Run ``cli.main`` and return the mocked stream beside the outcome.

        Args:
            argv: Arguments after the program name.

        Returns:
            ``(exit_code, stdout, stderr, stream)``.
        """
        stream = Mock(return_value={"results": {}, "errors": {}})
        with patch("photokin.cli.process_manifest_stream", stream):
            code, stdout, stderr = self.run_cli(argv)
        return code, stdout, stderr, stream

    def config_passed_to(self, stream: Mock) -> utils.Config:
        """Return the ``Config`` the run handed to the analysis stream."""
        stream.assert_called_once()
        return stream.call_args.kwargs["cfg"]


class TestTranslateReachesConfig(_TranslateTestCase):
    """The flag's value lands on ``Config.translate_to`` for every input type."""

    def test_each_input_type_carries_the_stripped_language(self) -> None:
        folder = self.make_folder()
        image = os.path.join(folder, "box3_025.jpg")
        manifest = os.path.join(folder, "batch.json")
        with open(manifest, "w", encoding="utf-8") as handle:
            json.dump({"items": [{"path": image}]}, handle)

        for source in (folder, image, manifest):
            with self.subTest(source=os.path.basename(source)):
                code, _, _, stream = self.run_with_stream([source, "--translate", "  en "])

                self.assertIsNone(code)
                self.assertEqual(self.config_passed_to(stream).translate_to, "en")

    def test_omitted_flag_leaves_translation_off(self) -> None:
        folder = self.make_folder()

        code, _, stderr, stream = self.run_with_stream([folder])

        self.assertIsNone(code)
        self.assertIsNone(self.config_passed_to(stream).translate_to)
        self.assertIn("translate : none (--translate not given)", stderr)

    def test_an_empty_or_blank_language_is_refused(self) -> None:
        folder = self.make_folder()

        for value in ("", "   "):
            with self.subTest(value=value):
                code, stdout, stderr, stream = self.run_with_stream(
                    [folder, "--translate", value]
                )

                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")
                self.assertEqual(
                    self.usage_error(stderr),
                    [
                        (
                            "[ERROR] `--translate` needs a target language, but the "
                            "value given is empty."
                        ),
                        "Try: name one, such as --translate en",
                    ],
                )
                stream.assert_not_called()


class TestTranslateIsShown(_TranslateTestCase):
    """``--dry-run`` and ``--show-config`` both state the setting."""

    def test_dry_run_plan_states_the_extra_call(self) -> None:
        folder = self.make_folder()

        code, _, stderr, stream = self.run_with_stream(
            [folder, "--translate", "en", "--dry-run"]
        )

        self.assertIsNone(code)
        self.assertIn(f"translate : {_PLAN_ROW}", stderr)
        stream.assert_not_called()

    def test_show_config_reports_the_language(self) -> None:
        for argv, expected in ((["--translate", " French "], "French"), ([], None)):
            with self.subTest(argv=argv):
                code, stdout, _ = self.run_cli(["--show-config", *argv])

                self.assertIsNone(code)
                self.assertEqual(json.loads(stdout)["translate_to"], expected)

    def test_show_config_refuses_an_empty_language(self) -> None:
        code, stdout, stderr = self.run_cli(["--show-config", "--translate", " "])

        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("needs a target language", stderr)


class TestTranslateModeConflicts(_TranslateTestCase):
    """Modes that make no model call refuse the flag, as they refuse sidecars."""

    def test_generate_manifest_refuses_translate(self) -> None:
        folder = self.make_folder()
        out_path = os.path.join(folder, "generated.json")

        code, _, stderr, stream = self.run_with_stream(
            [folder, "--generate-manifest", out_path, "--translate", "en"]
        )

        self.assertEqual(code, 2)
        self.assertEqual(
            self.usage_error(stderr)[0],
            "[ERROR] `--generate-manifest` makes no model call, so `--translate en` "
            "has nothing to translate.",
        )
        self.assertFalse(os.path.exists(out_path))
        stream.assert_not_called()

    def test_every_rename_mode_refuses_translate(self) -> None:
        folder = self.make_folder()

        for flag, _dest in cli._RENAME_MODE_FLAGS:
            with self.subTest(flag=flag):
                argv = [folder, flag, "Box"] if flag == "--rename" else [flag, folder]
                code, _, stderr, stream = self.run_with_stream(
                    [*argv, "--translate", "Old French"]
                )

                self.assertEqual(code, 2)
                self.assertEqual(
                    self.usage_error(stderr)[0],
                    f"[ERROR] `{flag}` makes no model call, so "
                    '`--translate "Old French"` has nothing to translate.',
                )
                stream.assert_not_called()


if __name__ == "__main__":
    unittest.main()

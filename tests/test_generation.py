import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from workflow_controller.generation import NRPGenerator, read_api_key
from workflow_controller.__main__ import load_config


class NRPGenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.context = {"target": "F2", "max_proposals": 1, "seeds": [], "previous_results": []}
        self.client = Mock()
        self.proposals = [{"smiles": "CCO", "parent_id": None, "hypothesis": "test"}]
        self.payload = {"id": "nrp-test", "model": "qwen3-small", "usage": {"total_tokens": 42},
                        "choices": [{"finish_reason": "stop", "message": {
                            "content": json.dumps({"proposals": self.proposals})}}]}
        self.client.chat.completions.create.return_value.model_dump.return_value = self.payload
        self.generator = NRPGenerator(client=self.client)

    def test_nrp_chat_request_and_cached_response(self):
        first = self.generator.generate(self.context, self.path)
        self.assertEqual(first["proposals"], self.proposals)
        self.assertEqual(first, self.generator.generate(self.context, self.path))
        call = self.client.chat.completions.create
        self.assertEqual(call.call_count, 1)
        self.client.responses.create.assert_not_called()
        request = call.call_args.kwargs
        self.assertEqual(request["model"], "qwen3-small")
        self.assertEqual(request["max_tokens"], 6000)
        self.assertEqual(request["extra_body"], {"chat_template_kwargs": {"enable_thinking": False}})
        self.assertEqual(first["usage"]["tokens"]["total_tokens"], 42)

    def test_nrp_accepts_fenced_json(self):
        self.payload["choices"][0]["message"]["content"] = "```json\n" + json.dumps({"proposals": self.proposals}) + "\n```"
        self.assertEqual(self.generator.parse(self.payload)["proposals"], self.proposals)

    def test_changed_request_cannot_reuse_response(self):
        self.generator.generate(self.context, self.path)
        with self.assertRaisesRegex(RuntimeError, "differs"):
            self.generator.generate({**self.context, "max_proposals": 2}, self.path)
        self.assertEqual(self.client.chat.completions.create.call_count, 1)

    def test_nrp_rejects_truncation_refusal_and_wrong_schema(self):
        for payload in [
            {"choices": [{"finish_reason": "length"}]},
            {"choices": [{"finish_reason": "stop", "message": {"refusal": "no"}}]},
            {"choices": [{"finish_reason": "stop", "message": {"content": "{\"candidates\": []}"}}]},
        ]:
            with self.assertRaises(ValueError):
                self.generator.parse(payload)

    def test_nrp_unknown_outcome_is_not_retried(self):
        self.client.chat.completions.create.side_effect = RuntimeError("FAKE_NRP_SECRET")
        with self.assertRaises(RuntimeError):
            self.generator.generate(self.context, self.path)
        with self.assertRaisesRegex(RuntimeError, "No automatic retry"):
            self.generator.generate(self.context, self.path)
        self.assertEqual(self.client.chat.completions.create.call_count, 1)
        self.assertNotIn("FAKE_NRP_SECRET", (self.path / "error.json").read_text())

    def test_nrp_key_is_used_only_at_nrp_destination(self):
        env = self.path / "test.env"
        env.write_text("NRP_LLM_API_KEY=nrp-test-only\nOPENAI_API_KEY=openai-test-only\n")
        with patch("openai.OpenAI", return_value=self.client) as factory:
            NRPGenerator(env_file=env).generate(self.context, self.path / "generation")
        self.assertEqual(factory.call_args.kwargs["base_url"], "https://ellm.nrp-nautilus.io/v1")
        self.assertEqual(factory.call_args.kwargs["api_key"], "nrp-test-only")
        self.assertEqual(factory.call_args.kwargs["max_retries"], 0)
        self.assertNotIn("nrp-test-only", (self.path / "generation/request.json").read_text())


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "config.json"
        # No model loading, docking preflight, API calls, or credentials are needed.
        for target in ("workflow_controller.__main__.Week1Predictor", "workflow_controller.docking.DockstringDocker"):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        chemistry = patch("workflow_controller.__main__.RDKitChemistry", return_value=Mock(limits={}, settings={}))
        chemistry.start()
        self.addCleanup(chemistry.stop)

    def load(self, generation):
        self.path.write_text(json.dumps({"mode": "live", "round": {"run_id": "config_test"},
                                         "model_dir": "model", "generation": generation}))
        return load_config(self.path)[1].generator

    def test_live_configuration_defaults_to_nrp(self):
        generator = self.load({})
        self.assertIsInstance(generator, NRPGenerator)
        self.assertEqual(generator.model, "qwen3-small")
        self.assertEqual(generator.base_url, "https://ellm.nrp-nautilus.io/v1")

    def test_existing_explicit_nrp_configuration_still_works(self):
        self.assertEqual(self.load({"provider": "nrp", "temperature": 0.5}).temperature, 0.5)

    def test_other_providers_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Only NRP"):
            self.load({"provider": "openai"})


class EnvTests(unittest.TestCase):
    def test_blank_and_wrong_provider_keys_are_unconfigured(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            for text in ["NRP_LLM_API_KEY=\n", "OPENAI_API_KEY=openai-test-only\n"]:
                path.write_text(text)
                with self.assertRaisesRegex(RuntimeError, "NRP_LLM_API_KEY is unconfigured"):
                    read_api_key(path)

    def test_dotenv_is_parsed_without_interpolation_or_environment_changes(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / ".env"
            path.write_text('NRP_LLM_API_KEY="test-${OTHER}-literal"\nOTHER=unrelated\n')
            self.assertEqual(read_api_key(path), "test-${OTHER}-literal")
            self.assertNotIn("OTHER", os.environ)
            self.assertNotIn("NRP_LLM_API_KEY", os.environ)

    def test_alternate_api_key_env_name(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / ".env"
            path.write_text(
                "NRP_LLM_API_KEY=primary-key\nNRM_LLM_API_KEY_TWO=secondary-key\n"
            )
            self.assertEqual(read_api_key(path), "primary-key")
            self.assertEqual(
                read_api_key(path, key_name="NRM_LLM_API_KEY_TWO"), "secondary-key"
            )


if __name__ == "__main__":
    unittest.main()

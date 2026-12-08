"""Runner-advertised object prefixes remain allowlisted."""
import pytest
from livepeer_tool_adapter.uploader import DEFAULT_OUTPUT_PREFIX, resolve_output_prefix


class TestResolve:
    def test_allowlisted_prefixes_pass(self):
        assert resolve_output_prefix("ingest/tool-edit") == "ingest/tool-edit"
        assert resolve_output_prefix("tool-outputs") == "tool-outputs"

    @pytest.mark.parametrize("bad", [None, "", "ingest", "ingest/other", "../tool-outputs",
                                     "ingest/tool-edit/../../x", "/ingest/tool-edit", 7, ["ingest/tool-edit"]])
    def test_anything_else_is_the_default(self, bad):
        assert resolve_output_prefix(bad) == DEFAULT_OUTPUT_PREFIX

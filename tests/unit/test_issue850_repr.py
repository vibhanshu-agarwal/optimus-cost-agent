from dataclasses import replace

from optimus.acp.conversation import ConversationSanitizer, build_conversation_sanitizer_inputs
from optimus.acp.launch_approvals import DurableApprovalLookup, build_approval_record, serialize_approval_record
from optimus.acp.trusted_paths import WorkspaceIdentity, present_git_context
from optimus.guardrails.mcp_trust import MCPServerManifest
from optimus.guardrails.permissions import ToolSurface
from optimus.guardrails.pre_tool import PreToolRequest
from optimus.runtime.modes import ExecutionMode


def test_approval_record_repr_hides_url_query_and_fragment():
    identity = WorkspaceIdentity(
        format_version=3,
        lexical_path="/tmp/ws",
        canonical_path="/tmp/ws",
        device=1,
        inode=2,
        git_context=present_git_context("/tmp/ws", "/tmp/ws/.git"),
        digest="a" * 64,
    )
    url = "https://gateway.example/v1?token=query-canary#fragment-canary"
    record = build_approval_record(
        mode="durable",
        workspace_identity=identity,
        security_literals={"OPTIMUS_GATEWAY_URL": url},
        secret_fingerprints={},
        monotonic_grants={},
        model_observation="test-model",
        hmac_key=b"test-hmac-key-32-bytes-long!!!!",
    )
    for value in (record, DurableApprovalLookup(record=record, state="current")):
        assert "query-canary" not in repr(value)
        assert "fragment-canary" not in repr(value)
        assert "appr_" in repr(value)
    assert record.security_literals["OPTIMUS_GATEWAY_URL"] == url
    assert "query-canary" in serialize_approval_record(record)


def test_sanitizer_input_repr_hides_secrets_and_preserves_sanitization(tmp_path):
    secret = "synthetic-sanitizer-canary"  # pragma: allowlist secret - synthetic fixture
    inputs = build_conversation_sanitizer_inputs({"OPTIMUS_API_KEY": secret}, workspace_root=tmp_path)
    assert secret not in repr(inputs)
    assert "path_aliases" in repr(inputs)
    assert inputs.known_secrets == (secret,)
    assert secret not in ConversationSanitizer(inputs).sanitize(secret)


def test_mcp_manifest_and_enclosing_request_repr_hide_environment():
    secret = "synthetic-mcp-canary"  # pragma: allowlist secret - synthetic fixture
    manifest = MCPServerManifest(server_id="example", command=("server",), tools=(), env={"TOKEN": secret})
    request = PreToolRequest(
        run_id="run1",
        session_id=None,
        execution_mode=ExecutionMode.PLAN,
        tool_surface=ToolSurface.MCP,
        action="inspect",
        mcp_manifest=manifest,
    )
    for value in (manifest, request):
        assert secret not in repr(value)
        assert "example" in repr(value)
    assert manifest.env["TOKEN"] == secret
    assert replace(manifest, env={"TOKEN": "changed"}).manifest_hash() != manifest.manifest_hash()

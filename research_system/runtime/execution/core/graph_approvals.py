"""Graph admission, approval identity and result selection."""

from __future__ import annotations

from research_system.runtime.core.approvals import (
    approval_policy_fingerprint,
)
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.core.tool_registry import CoreToolError
from research_system.runtime.event_store import (
    record_runtime_failure,
)
from research_system.runtime.execution.core.execution_context import (
    GraphExecutionError,
    GraphGovernanceError,
)
from research_system.runtime.execution.core.graph_cache import GraphCache
from research_system.runtime.execution.core.graph_checkpoints import GraphCheckpoints
from research_system.runtime.storage.jsonl import write_json
from research_system.schemas.execution_graph import (
    ExecutionGraph,
    ExecutionNode,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
    GateEvaluation,
    NodeExecutionState,
)


class GovernedGraph(GraphCheckpoints, GraphCache):
    def _new_snapshot(
        self,
        *,
        graph: ExecutionGraph,
        run_id: str,
        thread_id: str,
        request_id: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> ExecutionRunSnapshot:
        graph = self._prepare_approvals(
            graph,
            run_id=run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        validation = self.scheduler.validate(graph)
        if not validation.valid:
            raise GraphExecutionError(
                f"invalid execution graph: {';'.join(validation.errors)}"
            )
        self._validate_graph_governance(graph, run_id=run_id)
        snapshot = ExecutionRunSnapshot(
            run_id=run_id,
            thread_id=thread_id,
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            graph=graph.model_copy(deep=True),
            node_states={
                node.node_id: NodeExecutionState(
                    node_id=node.node_id, status=node.status
                )
                for node in graph.nodes
                if node.node_kind == "subagent"
            },
        )
        pending_approvals = self._pending_approval_ids(snapshot)
        if pending_approvals:
            self._set_run_status(snapshot, "waiting_approval")
            self._emit("graph_approval_required", approval_ids=pending_approvals)
        self._emit(
            "graph_snapshot_created",
            **self._write_snapshot_checkpoint(
                snapshot.model_dump(mode="json"),
                checkpoint_kind="created",
            ),
        )
        return snapshot

    def _validate_graph_governance(self, graph: ExecutionGraph, *, run_id: str) -> None:
        governance = graph.governance
        for node in graph.nodes:
            if node.node_kind != "subagent":
                continue
            unknown_tools = set(node.tools) - set(governance.allowed_tools)
            if unknown_tools:
                raise GraphGovernanceError(
                    f"node requests tools outside sandbox: {node.node_id}:{sorted(unknown_tools)}"
                )
            unknown_permissions = set(node.permissions) - set(
                governance.allowed_permissions
            )
            if unknown_permissions:
                raise GraphGovernanceError(
                    f"node requests permissions outside sandbox: {node.node_id}:{sorted(unknown_permissions)}"
                )
            if node.max_attempts > governance.max_retries_per_node + 1:
                raise GraphGovernanceError(
                    f"node retry limit exceeds governance: {node.node_id}"
                )
            if (
                governance.idempotency_required
                and node.side_effect_level in {"write_local", "write_external"}
                and not node.idempotency_key
            ):
                raise GraphGovernanceError(
                    f"side-effecting node requires idempotency key: {node.node_id}"
                )
        estimated_tokens = sum(node.estimated_tokens for node in graph.nodes)
        estimated_cost = sum(node.estimated_cost for node in graph.nodes)
        if (
            governance.token_budget is not None
            and estimated_tokens > governance.token_budget
        ):
            raise GraphGovernanceError("estimated token budget exceeded")
        if (
            governance.cost_budget is not None
            and estimated_cost > governance.cost_budget
        ):
            raise GraphGovernanceError("estimated cost budget exceeded")

    def _node_requires_approval(self, node: ExecutionNode) -> bool:
        if node.side_effect_level in {
            "write_local",
            "write_external",
        }:
            return True
        if self.tool_registry is None:
            return False
        for tool_name in node.tools:
            try:
                if self.tool_registry.definition(tool_name).requires_approval:
                    return True
            except CoreToolError as exc:
                # A pack-local tool may not be registered in Core. Check the remaining tools.
                record_runtime_failure("graph.tool_definition", exc)
        return False

    def _prepare_approvals(
        self,
        graph: ExecutionGraph,
        *,
        run_id: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> ExecutionGraph:
        if not graph.governance.require_human_approval_for_high_risk:
            return graph
        changed = False
        nodes: list[ExecutionNode] = []
        for node in graph.nodes:
            if node.node_kind != "subagent" or not self._node_requires_approval(node):
                nodes.append(node)
                continue
            approval_id = self._bind_approval(graph, node, run_id, user_id, tenant_id)
            if approval_id != node.approval_id:
                node = node.model_copy(update={"approval_id": approval_id})
                changed = True
            nodes.append(node)
        if not changed:
            return graph
        return graph.model_copy(update={"nodes": nodes})

    def _pending_approval_ids_for_graph(
        self,
        graph: ExecutionGraph,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[str]:
        if not graph.governance.require_human_approval_for_high_risk:
            return []
        pending: list[str] = []
        for node in graph.nodes:
            if node.node_kind != "subagent" or not self._node_requires_approval(node):
                continue
            if node.approval_id and not self.approvals.validate(
                approval_id=node.approval_id,
                run_id=run_id,
                node_id=node.node_id,
                capability=str(node.capability),
                graph_revision=graph.revision,
                domain_id=graph.domain_id,
                domain_version=str(graph.metadata.get("domain_version") or "") or None,
                user_id=user_id,
                tenant_id=tenant_id,
                policy_fingerprint=approval_policy_fingerprint(graph, node),
                require_binding=True,
            ):
                pending.append(node.approval_id)
        return pending

    def _pending_approval_ids(self, snapshot: ExecutionRunSnapshot) -> list[str]:
        return self._pending_approval_ids_for_graph(
            snapshot.graph,
            snapshot.run_id,
            user_id=snapshot.user_id,
            tenant_id=snapshot.tenant_id,
        )

    def _rejected_approval_ids(self, snapshot: ExecutionRunSnapshot) -> list[str]:
        rejected: list[str] = []
        for node in snapshot.graph.nodes:
            if node.node_kind != "subagent" or not self._node_requires_approval(node):
                continue
            if not node.approval_id:
                continue
            approval = self.approvals.get(node.approval_id)
            if approval is not None and approval.status in {
                "rejected",
                "revoked",
                "expired",
            }:
                rejected.append(node.approval_id)
        return rejected

    def _mark_approval_rejection(self, snapshot: ExecutionRunSnapshot) -> None:
        approval_ids = self._rejected_approval_ids(snapshot)
        self._set_run_status(snapshot, "gated")
        existing = {item.gate_id for item in snapshot.gate_evaluations}
        for approval_id in approval_ids:
            gate_id = f"approval:{approval_id}"
            if gate_id in existing:
                continue
            snapshot.gate_evaluations.append(
                GateEvaluation(
                    gate_id=gate_id,
                    artifact_id="approval",
                    verdict="fail",
                    reason="人工审批已被拒绝、撤销或过期。",
                    blocking=True,
                )
            )
        self._emit("graph_run_gated_by_approval", approval_ids=approval_ids)

    def _result(self, snapshot: ExecutionRunSnapshot) -> ExecutionRunResult:
        snapshot.pending_approval_ids = self._pending_approval_ids(snapshot)
        # Keep the normalized approval view recoverable even when the caller
        # is returning immediately from an approval safe point.
        write_json(self.snapshot_path, snapshot.model_dump(mode="json"))
        artifacts = self.board.list_artifact_headers(run_id=snapshot.run_id)
        final_types = {
            contract.artifact_type
            for contract in self.registry.get(
                snapshot.graph.domain_id,
                version=self._graph_domain_version(snapshot),
            ).report_contracts
        }
        return ExecutionRunResult(
            snapshot=snapshot,
            artifact_ids=[artifact.artifact_id for artifact in artifacts],
            final_artifact_ids=[
                artifact.artifact_id
                for artifact in artifacts
                if artifact.artifact_type in final_types
            ],
        )

    def _bind_approval(
        self,
        graph: ExecutionGraph,
        node: ExecutionNode,
        run_id: str,
        user_id: str | None,
        tenant_id: str | None,
    ) -> str:
        approval_id = node.approval_id or f"approval_{generate_ulid()}"
        domain_version = str(graph.metadata.get("domain_version") or "").strip() or None
        policy_fingerprint = approval_policy_fingerprint(graph, node)
        existing = self.approvals.get(approval_id)
        bound = existing is not None and self.approvals.validate(
            approval_id=approval_id,
            run_id=run_id,
            node_id=node.node_id,
            capability=str(node.capability),
            graph_revision=graph.revision,
            domain_id=graph.domain_id,
            domain_version=domain_version,
            user_id=user_id,
            tenant_id=tenant_id,
            policy_fingerprint=policy_fingerprint,
            require_binding=True,
        )

        if existing is None or (existing.status == "pending" and not bound):
            # An unanswered approval can be rebound. A decision belongs to its original scope.
            reason = (
                f"高风险 Agent OS 节点 {node.node_id} ({node.capability}) 需要审批。"
            )
        elif existing.status == "approved" and not bound:
            approval_id = f"approval_{generate_ulid()}"
            reason = f"节点 {node.node_id} ({node.capability}) 的治理上下文已变更，需要重新审批。"
        else:
            return approval_id
        self.approvals.request(
            approval_id=approval_id,
            run_id=run_id,
            node_id=node.node_id,
            capability=str(node.capability),
            reason=reason,
            graph_revision=graph.revision,
            domain_id=graph.domain_id,
            domain_version=domain_version,
            user_id=user_id,
            tenant_id=tenant_id,
            policy_fingerprint=policy_fingerprint,
        )
        return approval_id

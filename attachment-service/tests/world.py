"""Shared helpers for the unittest suite (not collected as test_*)."""

from __future__ import annotations

from pathlib import Path

from service.store import Store, sha256_bytes

IDENTICAL_CONTENT = (
    b"COMMUNITY-SURVEY OFFLINE-EVIDENCE\n"
    b"marker: SAME-CONTENT-FOR-ALL-HEADLINE-ATTACHMENTS\n"
    b"case: SURV-COMM-01 / interview-agent-01\n"
    b"This small evidence file is collected on a disconnected device and\n"
    b"uploaded through a resumable chunk protocol.\n"
    b"END-OF-EVIDENCE\n"
)
CORRECTION_CONTENT = (
    b"CORRECTION-SCENE NOTE\n"
    b"This attachment is first authorized for public release.\n"
    b"The respondent later corrects the scope.\n"
    b"END-OF-CORRECTION-NOTE\n"
)


def bootstrap_world(store: Store, *, survey_id: str = "survey-1") -> dict:
    """Create actors + survey with fixed tokens and return their ids/tokens."""
    actors = {
        "agent-1": ("agent", "agent-token-1"),
        "agent-2": ("agent", "agent-token-2"),
        "resp-1": ("respondent", "resp-token-1"),
        "resp-2": ("respondent", "resp-token-2"),
        "resp-3": ("respondent", "resp-token-3"),
        "arb-1": ("arbitrator", "arb-token-1"),
        "staff-1": ("staff", "staff-token-1"),
    }
    for actor_id, (role, token) in actors.items():
        store.create_actor(role, actor_id, actor_id=actor_id, token=token)
    store.create_survey("Test survey", survey_id=survey_id)
    return {aid: token for aid, (_, token) in actors.items()}


def upload_chunks(store: Store, *, agent_id: str, respondent_id: str,
                  content: bytes, filename: str = "note.txt",
                  survey_id: str = "survey-1", chunk_size: int = 48,
                  only_seqs: list[int] | None = None,
                  complete: bool = True) -> str:
    """Drive the store layer through init -> chunks -> complete."""
    init = store.init_upload(
        survey_id=survey_id, agent_id=agent_id, respondent_id=respondent_id,
        filename=filename, size=len(content), sha256=sha256_bytes(content),
        chunk_size=chunk_size)
    aid = init["id"]
    total = init["total_chunks"]
    wanted = list(range(total)) if only_seqs is None else only_seqs
    for seq in wanted:
        start = seq * chunk_size
        store.put_chunk(aid, seq, content[start:start + chunk_size])
    if complete:
        store.complete_upload(aid)
    return aid


def preserve_before_withdrawal(store: Store, *, aid: str, arb_id: str = "arb-1",
                               dispute_title: str = "dispute") -> tuple[str, str]:
    dispute = store.create_dispute(survey_id="survey-1", title=dispute_title,
                                    target_attachment_id=aid, arbitrator_id=arb_id)
    pres = store.create_preservation(attachment_id=aid, dispute_id=dispute["id"],
                                     arbitrator_id=arb_id, reason="hold before withdrawal")
    return dispute["id"], pres["id"]


def original_path(store: Store, aid: str) -> Path:
    return store.root / store.rel_attachment_path(aid)

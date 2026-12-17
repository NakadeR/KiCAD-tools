"""Desktop completion notices contain no project or conversation content."""

import subprocess

from .jobs import State


def message(job):
    if job.state == State.APPLIED and job.error:
        return "変更を取り消せませんでした。履歴を確認してください。"
    if job.state == State.REVERTED and job.error:
        return "変更を再反映できませんでした。履歴を確認してください。"
    if (
        job.state == State.APPLIED
        and job.undo_record
        and job.undo_record.get("generation")
    ):
        return "変更を再反映して保存しました。"
    if job.state == State.REVIEW:
        if job.error:
            return "反映できませんでした。提案欄を確認してください。"
        if all(option.candidate.blocked for option in job.options):
            return "変更案の検査が終わりました。指摘を確認してください。"
        if job.rebased:
            return "最新の保存版で再検査しました。差分を確認してください。"
        if job.target_locks and not job.editor_target:
            return "変更案ができました。KiCad のロックを確認してください。"
        return "変更案ができました。差分を確認できます。"
    return {
        State.ANSWER: "回答が届きました。",
        State.APPLIED: "変更を反映し、保存しました。",
        State.REVERTED: "変更を元に戻して保存しました。",
        State.FAILED: "依頼の処理に失敗しました。",
        State.STALE: "変更箇所が競合しています。最新の図面を確認してください。",
        State.SAVED: "再検査を完了できませんでした。",
        State.INTERRUPTED: "反映を中断しました。KiCad 側の状態を確認してください。",
    }.get(job.state)


def send(number, body):
    subprocess.run(
        [
            "notify-send",
            "--app-name=KiCad Review",
            "--icon=kicad",
            "--expire-time=6000",
            f"KiCad Review　#{number}",
            body,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=True,
    )

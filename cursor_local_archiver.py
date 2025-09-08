#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cursor 대화 기록 로컬 아카이브
- macOS Cursor workspaceStorage 전역 스캔
- state.vscdb에서 chat/prompt 키만 추출
- Markdown + 요약 저장
- index.jsonl로 메타 누적
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import List, Dict, Any, Tuple

# 기본 출력 루트 (요청 경로)
DEFAULT_OUT_ROOT = "./cursor-chat-archive"

# macOS 기본 Cursor 경로
DEFAULT_SCAN_ROOT = os.path.expanduser('~/Library/Application Support/Cursor/User/workspaceStorage')

CHAT_KEY_HINTS = (
    "aiservice.prompts",    # 실제 AI 채팅 데이터
    "aiservice.generations", # 개별 프롬프트들
)

def ensure_out_root(root: Path) -> Path:
    """출력 루트 생성. 권한 없으면 홈 경로로 폴백."""
    try:
        root.mkdir(parents=True, exist_ok=True)
        # 쓰기 테스트
        test = root / ".write-test"
        test.write_text("ok", encoding="utf-8")
        test.unlink(missing_ok=True)
        return root
    except Exception as e:
        fallback = Path.home() / "cursor-chat-archive"
        fallback.mkdir(parents=True, exist_ok=True)
        print(f"[WARN] '{root}'에 쓸 수 없습니다({e}). 홈으로 폴백 → {fallback}", file=sys.stderr)
        return fallback

def find_state_dbs(scan_root: Path) -> List[Path]:
    """workspaceStorage 하위의 state.vscdb 파일들 찾기"""
    if not scan_root.exists():
        return []
    # 해시 폴더/*/state.vscdb
    pattern = str(scan_root / "**" / "state.vscdb")
    return [Path(p) for p in glob.glob(pattern, recursive=True)]

def copy_locked_db(src: Path) -> Path:
    """열린 DB 락을 피하기 위해 임시 복사본 사용"""
    tmp = Path(tempfile.mkstemp(prefix="cursor_state_", suffix=".vscdb")[1])
    shutil.copy2(src, tmp)
    return tmp

def select_rows(db_path: Path) -> List[Tuple[int, str, str]]:
    """ItemTable 전체 읽기"""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    cur = con.cursor()
    try:
        rows = cur.execute("SELECT rowid, key, value FROM ItemTable").fetchall()
        return rows
    finally:
        con.close()

def looks_like_chat_key(key: str) -> bool:
    k = key.lower()
    return any(h in k for h in CHAT_KEY_HINTS)

def normalize_messages(obj: Any) -> List[Dict[str, Any]]:
    """
    다양한 내부 포맷을 [{role, content}]로 정규화
    """
    if isinstance(obj, dict):
        for k in ("messages", "chat", "items"):
            if isinstance(obj.get(k), list):
                return obj[k]
        # 세션 배열 합치기
        if isinstance(obj.get("sessions"), list):
            msgs: List[Dict[str, Any]] = []
            for s in obj["sessions"]:
                if isinstance(s, dict) and isinstance(s.get("messages"), list):
                    msgs.extend(s["messages"])
            if msgs:
                return msgs
    if isinstance(obj, list):
        # aiService.generations 형태 처리
        if obj and isinstance(obj[0], dict) and "generationUUID" in obj[0]:
            # 개별 프롬프트들을 메시지 형태로 변환
            msgs: List[Dict[str, Any]] = []
            for item in obj:
                if isinstance(item, dict) and "textDescription" in item:
                    msgs.append({
                        "role": "user",
                        "content": item["textDescription"],
                        "timestamp": item.get("unixMs"),
                        "uuid": item.get("generationUUID"),
                        "type": item.get("type", "unknown")
                    })
            return msgs
        # aiService.prompts 형태 처리 (일반적인 메시지 배열)
        if obj and isinstance(obj[0], dict):
            # 메시지에 role이 없으면 user로 설정
            msgs: List[Dict[str, Any]] = []
            for item in obj:
                if isinstance(item, dict):
                    # role이 없으면 user로 기본 설정
                    if "role" not in item:
                        item["role"] = "user"
                    msgs.append(item)
            return msgs
        return obj
    return []

def stringify_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        buf = []
        for x in content:
            if isinstance(x, dict):
                buf.append(str(x.get("text", "")))
            else:
                buf.append(str(x))
        return "\n".join(buf)
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return str(content)

def render_markdown(meta: Dict[str, Any], messages: List[Dict[str, Any]], summary_text: str) -> str:
    head = ["---"]
    for k, v in meta.items():
        head.append(f"{k}: {v}")
    head.append("---\n")

    body = []
    if summary_text:
        body.append("## Summary\n")
        body.append(summary_text + "\n")

    body.append("## Conversation\n")
    for i, m in enumerate(messages, 1):
        if isinstance(m, dict):
            role = (m.get("role") or m.get("author") or "unknown").lower()
            text = stringify_content(m.get("content") or m.get("text"))
        else:
            role = "unknown"
            text = stringify_content(m)
        body.append(f"### {i}. {role}")
        body.append(text)
        body.append("")

    return "\n".join(head + body)

def render_markdown_simple(meta: Dict[str, Any], messages: List[Dict[str, Any]]) -> str:
    """요약 없이 원문만 저장하는 간단한 마크다운 렌더링"""
    head = [
        f"# Cursor Chat Archive",
        "",
        f"**Export Time**: {meta['exported_at']}",
        f"**First Chat Date**: {meta.get('first_chat_date', 'N/A')}",
        f"**Source Key**: {meta['source_key']}",
        f"**Workspace**: {meta['workspace']}",
        f"**Workspace Hash**: {meta.get('workspace_hash', 'N/A')}",
        f"**Row ID**: {meta['rowid']}",
        "",
        "---",
        ""
    ]

    body = []
    body.append("## Conversation\n")
    for i, m in enumerate(messages, 1):
        if isinstance(m, dict):
            role = (m.get("role") or m.get("author") or "unknown").lower()
            text = stringify_content(m.get("content") or m.get("text"))
            
            # 개별 프롬프트 메타데이터 추가
            if m.get("uuid") and m.get("timestamp"):
                timestamp = dt.datetime.fromtimestamp(m["timestamp"] / 1000).strftime("%Y-%m-%d %H:%M:%S")
                body.append(f"### {i}. {role} ({timestamp})")
                if m.get("type"):
                    body.append(f"**Type**: {m['type']} | **UUID**: {m['uuid']}")
                body.append("")
            else:
                body.append(f"### {i}. {role}")
        else:
            role = "unknown"
            text = stringify_content(m)
            body.append(f"### {i}. {role}")
        
        body.append(text)
        body.append("")

    return "\n".join(head + body)

def safe_name(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", s)[:80]

def generate_meaningful_filename(messages: List[Dict[str, Any]], source_key: str, rowid: int) -> str:
    """메시지 내용을 기반으로 의미 있는 파일명 생성"""
    if not messages:
        return f"{source_key}__{rowid}.md"
    
    # 첫 번째 메시지의 내용을 기반으로 제목 생성
    first_msg = messages[0]
    if isinstance(first_msg, dict):
        # content 필드 먼저 확인, 없으면 text 필드 확인
        content = first_msg.get("content", "")
        if not content:
            content = first_msg.get("text", "")
    else:
        content = str(first_msg)
    
    # 내용이 너무 길면 첫 번째 줄만 사용
    if len(content) > 100:
        # 첫 번째 줄만 추출 (개행 문자 기준)
        first_line = content.split('\n')[0]
        content = first_line[:50] if len(first_line) > 50 else first_line
    
    # 특수문자 제거 및 안전한 파일명으로 변환
    safe_content = re.sub(r"[^a-zA-Z0-9가-힣\s_-]", "", content)
    safe_content = re.sub(r"\s+", "_", safe_content.strip())
    
    # 빈 문자열이거나 너무 짧으면 기본값 사용
    if not safe_content or len(safe_content) < 3:
        safe_content = f"{source_key}_{rowid}"
    
    # 파일명 길이 제한 (확장자 포함해서 100자 이내)
    if len(safe_content) > 80:
        safe_content = safe_content[:80]
    
    return f"{safe_content}.md"

def get_first_chat_date(messages: List[Dict[str, Any]]) -> str:
    """메시지 리스트에서 첫 번째 채팅 날짜 추출"""
    for msg in messages:
        if isinstance(msg, dict) and msg.get("timestamp"):
            try:
                # timestamp가 unixMs 형태인 경우
                timestamp = msg["timestamp"]
                if isinstance(timestamp, (int, float)):
                    # 밀리초를 초로 변환
                    if timestamp > 1e10:  # 밀리초인 경우
                        timestamp = timestamp / 1000
                    date = dt.datetime.fromtimestamp(timestamp)
                    return date.strftime("%Y-%m-%d")
            except (ValueError, OSError):
                continue
    # 타임스탬프가 없거나 파싱 실패시 "날짜 미상" 반환
    return "날짜_미상"

def get_workspace_name(db_path: Path) -> str:
    """워크스페이스 이름 추출"""
    try:
        tmp = copy_locked_db(db_path)
        con = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
        cur = con.cursor()
        
        # 1. workbench.backgroundComposer.workspacePersistentData 확인
        rows = cur.execute("SELECT value FROM ItemTable WHERE key = 'workbench.backgroundComposer.workspacePersistentData'").fetchall()
        if rows:
            data = json.loads(rows[0][0])
            if 'cachedSelectedRemote' in data and 'url' in data['cachedSelectedRemote']:
                # Git 저장소 이름 추출
                url = data['cachedSelectedRemote']['url']
                if 'github.com/' in url:
                    repo_name = url.split('github.com/')[-1].replace('.git', '')
                    con.close()
                    tmp.unlink(missing_ok=True)
                    return repo_name
            if 'rootUri' in data and 'path' in data['rootUri']:
                # 로컬 경로에서 폴더명 추출
                path = data['rootUri']['path']
                folder_name = Path(path).name
                con.close()
                tmp.unlink(missing_ok=True)
                return folder_name
        
        # 2. debug.selectedroot 확인
        rows = cur.execute("SELECT value FROM ItemTable WHERE key = 'debug.selectedroot'").fetchall()
        if rows:
            path = rows[0][0]
            if path.startswith('file://'):
                # URL 디코딩 후 경로 추출
                import urllib.parse
                decoded_path = urllib.parse.unquote(path[7:])  # file:// 제거 후 디코딩
                path_parts = Path(decoded_path).parts
                # .vscode/launch.json의 상위 폴더 찾기
                if '.vscode' in path_parts:
                    vscode_idx = path_parts.index('.vscode')
                    if vscode_idx > 0:
                        folder_name = path_parts[vscode_idx - 1]
                        con.close()
                        tmp.unlink(missing_ok=True)
                        return folder_name
                else:
                    # .vscode가 없으면 마지막 폴더명 사용
                    folder_name = Path(decoded_path).name
                    if folder_name != '.vscode':
                        con.close()
                        tmp.unlink(missing_ok=True)
                        return folder_name
            elif path.startswith('vscode-userdata:'):
                # vscode-userdata 경로는 임시/설정 워크스페이스로 간주
                con.close()
                tmp.unlink(missing_ok=True)
                return db_path.parent.name  # 해시값 사용
        
        # 3. 기타 워크스페이스 관련 키들 확인
        rows = cur.execute("SELECT key, value FROM ItemTable WHERE key LIKE '%workspace%' OR key LIKE '%folder%' OR key LIKE '%root%' LIMIT 10").fetchall()
        for key, value in rows:
            if 'path' in value.lower() and 'file://' in value:
                import urllib.parse
                try:
                    decoded_path = urllib.parse.unquote(value)
                    if '/Desktop/' in decoded_path and not decoded_path.endswith('.vscode'):
                        folder_name = Path(decoded_path).name
                        # .vscode 폴더명은 제외
                        if folder_name != '.vscode':
                            con.close()
                            tmp.unlink(missing_ok=True)
                            return folder_name
                except:
                    continue
        
        con.close()
        tmp.unlink(missing_ok=True)
    except Exception:
        pass
    
    # 기본값: 해시값
    return db_path.parent.name

def archive_from_db(db_path: Path, out_root: Path) -> int:
    """단일 state.vscdb에서 추출/저장. 저장 파일 수 반환."""
    # 워크스페이스 해시(상위 폴더명)
    workspace_hash = db_path.parent.name
    workspace_name = get_workspace_name(db_path)
    # 동시 접근 방지 위해 임시 복사본 사용
    tmp = copy_locked_db(db_path)
    try:
        rows = select_rows(tmp)
    except Exception as e:
        print(f"[WARN] DB 읽기 실패: {db_path} ({e})", file=sys.stderr)
        return 0
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass

    index_path = out_root / "index.jsonl"
    exported = 0
    workspace_dirs = {}  # 날짜별 워크스페이스 폴더 관리

    for rowid, key, value in rows:
        if not looks_like_chat_key(key):
            continue
        # JSON 파싱
        try:
            obj = json.loads(value)
        except Exception:
            continue

        msgs = normalize_messages(obj)
        if not msgs:
            # dict 안쪽을 한 번 더 뒤져봄
            if isinstance(obj, dict):
                for _, v in obj.items():
                    if isinstance(v, (list, dict)):
                        cand = normalize_messages(v)
                        if cand:
                            msgs = cand
                            break
        if not msgs:
            continue

        # 첫 번째 채팅 날짜 추출
        chat_date = get_first_chat_date(msgs)
        
        # 날짜별 워크스페이스 폴더 생성
        if chat_date not in workspace_dirs:
            safe_workspace_name = safe_name(workspace_name)
            workspace_dirs[chat_date] = out_root / chat_date / safe_workspace_name
            workspace_dirs[chat_date].mkdir(parents=True, exist_ok=True)

        # 메타 & 파일명
        ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        meta = {
            "exported_at": ts,
            "source_key": key,
            "rowid": rowid,
            "workspace": workspace_name,
            "workspace_hash": workspace_hash,
            "first_chat_date": chat_date,
        }
        
        # 의미 있는 파일명 생성
        name = generate_meaningful_filename(msgs, key, rowid)
        md_path = workspace_dirs[chat_date] / name
        md_path.write_text(render_markdown_simple(meta, msgs), encoding="utf-8")

        # 인덱스 누적
        with index_path.open("a", encoding="utf-8") as f:
            rec = dict(meta)
            rec.update({
                "path": str(md_path),
                "title": (msgs[0].get("content", "") if isinstance(msgs[0], dict) else str(msgs[0]))[:80] if msgs and msgs[0] else "",
                "size": md_path.stat().st_size
            })
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        exported += 1

    return exported

def main():
    ap = argparse.ArgumentParser(description="Cursor chat → local archive")
    ap.add_argument("--scan", type=str, default=DEFAULT_SCAN_ROOT,
                    help="state.vscdb를 찾을 workspaceStorage 루트 경로")
    ap.add_argument("--out", type=str, default=DEFAULT_OUT_ROOT,
                    help="저장 루트 (기본: /cursor-chat-archive, 권한 없으면 홈으로 폴백)")
    args = ap.parse_args()

    scan_root = Path(args.scan).expanduser()
    out_root = ensure_out_root(Path(args.out))

    dbs = find_state_dbs(scan_root)
    if not dbs:
        print(f"[INFO] state.vscdb를 찾지 못했습니다: {scan_root}", file=sys.stderr)
        sys.exit(0)

    total = 0
    for db in dbs:
        count = archive_from_db(db, out_root)
        print(f"[OK] {db} → {count} files")
        total += count

    print(f"[DONE] 총 {total}개 저장. 루트: {out_root}")

if __name__ == "__main__":
    main()

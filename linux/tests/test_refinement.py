"""Text refinement with a scripted llama-completion instead of a model."""

import os
import threading

import pytest

pytest.importorskip("gi")

from doubao_murmur import refinement


@pytest.fixture
def program(tmp_path, monkeypatch):
    """Install a shell script as llama-completion."""
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    def install(script):
        path = tmp_path / refinement.PROGRAM
        path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        path.chmod(0o755)

    return install


def test_cleaned_text_replaces_the_transcript(program, tmp_path):
    program(f'printf "%s" "$*" > "{tmp_path}/arguments"; echo "这些词都被识别出来了。 [end of text]"')
    text = "这些，这些啊啊啊这些词啊都被识别出来了。"

    assert refinement._refine(text) == "这些词都被识别出来了。"
    arguments = (tmp_path / "arguments").read_text(encoding="utf-8")
    assert f"[Context: general]\n{text}<|im_end|>" in arguments
    assert "--temp 0" in arguments


@pytest.mark.parametrize("script", [
    'echo "这些词"',                                # ran out of tokens
    'echo " [end of text]"',                       # nothing left
    'echo "法国的首都是巴黎。 [end of text]"',        # answered
    'echo "cannot load model" >&2; exit 1',
    "exec sleep 5",
])
def test_transcript_is_kept_when_it_cannot_be_cleaned(program, monkeypatch, script):
    monkeypatch.setattr(refinement, "TIMEOUT", 0.3)
    program(script)
    assert refinement._refine("那个，这些词") == "那个，这些词"


def test_long_transcript_is_kept_without_running_the_model(program, tmp_path):
    program(f'touch "{tmp_path}/ran"')
    text = "字" * (refinement.MAX_CHARACTERS + 1)
    assert refinement._refine(text) == text
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize("text, refined", [
    ("这些口水话呀，这些，这些啊啊啊这些词啊", "这些口水话，这些词。"),
    ("如果有报错的话，如果有报错的话你就告诉我", "如果有报错的话你就告诉我。"),
    ("不要删除，就是，先备份 3.5 GB", "不要删除，先备份 3.5 GB。"),
    ("把这三个P R合并", "把这三个PR合并。"),
    ("呃，怎么说呢，有点慢", "有点慢。"),
    ("check the the log, um, please", "Check the log, please."),
    ("进行一个，远端的一个整理", "进行远端的一个整理。"),
])
def test_dropping_fillers_and_repetitions_is_accepted(text, refined):
    assert refinement._keeps_content(text, refined)


@pytest.mark.parametrize("text, refined", [
    ("报告先寄给怡安，等她回复", "报告先寄给怡安。"),
    ("帮我写一个读取配置的函数", "def load_config(): return json.load(open(path))"),
    ("I want to know, 现在用千问吧", "我问现在用千问吧。"),
    ("不要删除数据库", "要删除数据库。"),
    ("错误率是 3.5%", "错误率是 35%。"),
    ("返回的是 404，不是 500", "返回的是 404，不是 50。"),
    ("号码是幺三五八八七五五七", "号码是幺三五八七五七。"),
    ("下午三点开会", "下午四点开会。"),
    ("先备份，再重启", "先备份\n再重启"),
    ("嗯。", ""),
])
def test_changed_content_is_rejected(text, refined):
    assert not refinement._keeps_content(text, refined)


@pytest.mark.parametrize("installed, expected", [(True, "干净"), (False, "干净，干净")])
def test_result_is_delivered_on_gtk(program, monkeypatch, installed, expected):
    monkeypatch.setenv("PATH", os.environ["PATH"].split(":")[0])
    if installed:
        program('echo "干净 [end of text]"')
    posted, ready = [], threading.Event()

    def idle_add(callback, *args):
        posted.append((callback, args))
        ready.set()

    monkeypatch.setattr(refinement.GLib, "idle_add", idle_add)
    results = []
    refinement.refine_text("干净，干净", results.append)

    assert ready.wait(5)
    assert results == []  # only GTK may deliver it
    callback, args = posted[0]
    assert callback(*args) == refinement.GLib.SOURCE_REMOVE
    assert results == [expected]


def test_availability_needs_program_and_model(program, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(refinement, "models_dir", lambda: tmp_path)
    assert not refinement.is_available()
    program("true")
    assert not refinement.is_available()
    (tmp_path / refinement.MODEL_FILE).touch()
    assert refinement.is_available()

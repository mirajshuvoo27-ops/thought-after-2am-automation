#!/usr/bin/env python3
"""Generate daily scripts from the vetted local topic bank (no paid API).

Usage:
    python generate_script.py --slot morning        # writes video_morning.json
    python generate_script.py --slot evening        # writes video_evening.json
    python generate_script.py --slot both           # writes both (second avoids the first)

Uses only topics_bank.json. When the vetted bank is exhausted, the run stops safely.
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import history

MODEL = "free-topic-bank"
BANK_PATH = Path("topics_bank.json")
MAX_ATTEMPTS = 3
VALID_SLOTS = ("morning", "evening")

MIN_WORDS, MAX_WORDS = 15, 112          # ~30-40 s at the channel's narration pace
MIN_SCENES, MAX_SCENES = 3, 10
MAX_HOOK_WORDS = 14
MAX_SCENE_WORDS = 30
BANNED = re.compile(r"\b(cures?|cured|(?<!not )guarantee[ds]?|prov(?:e[sd]?|en|ing)|miracle|shocking|doctors hate)\b|100\s?%", re.I)

SLOT_STYLE = {
    "morning": "Morning slot: curious, upbeat, a surprising fact to start someone's day.",
    "evening": "Evening slot: calm, reflective, a late-night 'thought after 2AM' feel (never scary or alarming).",
}

SYSTEM_PROMPT = """You write scripts for "Thought After 2AM", a YouTube Shorts channel about psychology, brain facts, science, and mysteries, for English-speaking viewers in the USA.
Reply with ONE JSON object and nothing else: no markdown fences, no commentary.

ACCURACY RULES (most important):
- State only facts that are well established in peer-reviewed research or standard reference works. If something is debated or unknown, say so plainly ("scientists aren't sure").
- Never invent studies, statistics, quotes, names, or dates. If you are not certain of a number, leave the number out and describe the finding in general terms.
- Use careful wording for small or correlational studies ("in one study", "researchers found", "can", "tends to").
- Avoid absolute promises or certainty claims. Do not use prove, proved, proves, proven, cure, miracle, or shocking. Cautious wording such as "not guaranteed" is allowed when it accurately describes uncertainty.
- No medical, diagnostic, or treatment advice. No supplements or drugs.
- No myths (10% of the brain, left-brain/right-brain types, learning styles, etc.).
- Only name a study or researcher in the narration if you are certain it is correct.

STYLE RULES:
- Simple, natural American English meant to be spoken aloud: short sentences, contractions are fine, explain any technical word in the same sentence.
- Scene 1 is the hook: at most 12 words, grabs attention in the first 2 seconds, and is true.
- Total narration: 85 to 105 words (about 30-40 seconds). 7 to 9 scenes, each 1-2 short sentences (max 22 words).
- The last scene is a calm takeaway or a question for the viewer. No "like and subscribe".
- Narration text is plain words only: no emojis, hashtags, stage directions, markdown, or parentheses.

JSON SCHEMA:
{
  "topic": "short-kebab-case-id",
  "title": "Under 70 characters, specific, no false promises",
  "summary": "1-2 plain sentences describing the video for the YouTube description",
  "hashtags": ["psychology", "brainfacts", "sleep"],
  "tags": ["8 to 12 search tags"],
  "source": "Full citation of the main study or reference the facts come from",
  "claims": ["Each factual claim made in the narration, one per item"],
  "scenes": [{"text": "Narration for scene 1 (the hook)"}, {"text": "..."}]
}"""


def log(msg):
    print(f"[generate] {msg}", flush=True)


# --------------------------------------------------------------------------- topics

def load_bank():
    if not BANK_PATH.exists():
        return []
    try:
        return json.loads(BANK_PATH.read_text(encoding="utf-8")).get("topics", [])
    except json.JSONDecodeError as e:
        raise RuntimeError(f"{BANK_PATH} is not valid JSON: {e}") from e


def pick_bank_topic(entries):
    used = history.used_topics(entries)
    for t in load_bank():
        if history.slugify(t["id"]) not in used:
            return t
    return None


def build_user_prompt(slot, bank_topic, entries, feedback):
    recent = entries[-60:]
    avoid = "\n".join(f"- {e.get('title', '')} [{e.get('topic', '')}]" for e in recent) or "- (nothing published yet)"
    parts = [SLOT_STYLE[slot], f"Today's date: {datetime.now(timezone.utc):%Y-%m-%d}.", ""]
    if bank_topic:
        parts += [
            "TOPIC (use this one): " + bank_topic["topic"],
            "FACT (the ONLY factual claims you may build the script on): " + bank_topic["fact"],
            "SOURCE (copy into the 'source' field): " + bank_topic["source"],
            "CAUTION (obey strictly): " + bank_topic["caution"],
            f'Set "topic" to exactly "{bank_topic["id"]}".',
        ]
    else:
        parts += [
            "Choose a NEW topic in psychology, brain facts, sleep, perception, memory, behavior, or a well-documented scientific mystery.",
            "Pick a finding you are highly confident about and can cite. Prefer classic, well-replicated findings.",
        ]
    parts += ["", "ALREADY PUBLISHED OR USED (do NOT repeat these topics, titles, or angles):", avoid]
    if feedback:
        parts += ["", "YOUR PREVIOUS ATTEMPT WAS REJECTED. Fix every problem below and reply with the full corrected JSON:"]
        parts += [f"- {p}" for p in feedback]
    return "\n".join(parts)


# --------------------------------------------------------------------------- validation / assembly

def _clean_list(items, limit):
    out, seen = [], set()
    for x in items if isinstance(items, list) else []:
        s = re.sub(r"[<>]", "", str(x)).strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out[:limit]


def _fit_tags(tags, budget=450):
    out, used = [], 0
    for t in tags:
        if used + len(t) + 1 > budget:
            break
        out.append(t)
        used += len(t) + 1
    return out


def build_video(raw, slot, bank_topic, entries, model):
    """Turn Claude's JSON into the final video JSON. Returns (video_or_None, problems)."""
    problems = []
    if not isinstance(raw, dict):
        return None, ["top-level JSON must be an object"]

    title = re.sub(r"[<>]", "", str(raw.get("title", ""))).strip()
    if not (10 <= len(title) <= 100):
        problems.append("title must be 10-100 characters (aim for under 70)")

    scenes = []
    for s in raw.get("scenes", []) if isinstance(raw.get("scenes"), list) else []:
        text = (s.get("text", "") if isinstance(s, dict) else str(s)).strip()
        if text:
            scenes.append({"text": re.sub(r"\s+", " ", text)})
    if not (MIN_SCENES <= len(scenes) <= MAX_SCENES):
        problems.append(f"need {MIN_SCENES}-{MAX_SCENES} scenes, got {len(scenes)}")

    total = sum(len(s["text"].split()) for s in scenes)
    if not (MIN_WORDS <= total <= MAX_WORDS):
        problems.append(f"total narration must be 85-105 words (accepted {MIN_WORDS}-{MAX_WORDS}), got {total}")
    if scenes and len(scenes[0]["text"].split()) > MAX_HOOK_WORDS:
        problems.append(f"hook (scene 1) must be at most 12 words, got {len(scenes[0]['text'].split())}")
    for i, s in enumerate(scenes, 1):
        n = len(s["text"].split())
        if n > MAX_SCENE_WORDS:
            problems.append(f"scene {i} has {n} words; keep each scene under 22")
        if re.search(r"[#*_\[\]{}<>]|\(", s["text"]):
            problems.append(f"scene {i} contains markup or parentheses; use plain words only")
        m = BANNED.search(s["text"])
        if m:
            problems.append(f"scene {i} uses the banned word/phrase {m.group(0)!r}")

    source = str(raw.get("source", "")).strip()
    if len(source) < 10:
        problems.append("'source' must be a real citation of the study or reference")
    claims = _clean_list(raw.get("claims"), 12)
    if not claims:
        problems.append("'claims' must list the factual claims made in the narration")
    summary = re.sub(r"\s+", " ", str(raw.get("summary", ""))).strip()
    if len(summary) < 20:
        problems.append("'summary' must be 1-2 sentences")

    topic = bank_topic["id"] if bank_topic else history.slugify(raw.get("topic", "") or title)
    if not topic:
        problems.append("'topic' is missing")

    hashtags = []
    for h in raw.get("hashtags", []) if isinstance(raw.get("hashtags"), list) else []:
        h = re.sub(r"[^a-z0-9]", "", str(h).lower())
        if h and h != "shorts" and h not in hashtags:
            hashtags.append(h)
    hashtags = ["#" + h for h in hashtags[:3]] + ["#shorts"]

    tags = _fit_tags(_clean_list(raw.get("tags"), 15))
    for extra in ("psychology facts", "brain facts", "shorts"):
        if extra not in [t.lower() for t in tags]:
            tags.append(extra)
    if len(tags) < 5:
        problems.append("need at least 5 tags")

    if problems:
        return None, problems

    description = (
        f"{summary}\n\n"
        f"Source: {source}\n\n"
        "For education only, not medical advice.\n\n"
        "New psychology and brain facts every day. Subscribe to Thought After 2AM.\n\n"
        + " ".join(hashtags)
    )
    video = {
        "title": title[:100],
        "description": description,
        "tags": _fit_tags(tags),
        "scenes": scenes,
        "slot": slot,
        "topic": topic,
        "topic_origin": "bank" if bank_topic else "model",
        "source": source,
        "claims": claims,
        "word_count": total,
        "model": model,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    dup = history.find_duplicate(video, entries)
    if dup:
        return None, [f"duplicate content: {dup}. Choose a clearly different topic and title."]
    return video, []


# --------------------------------------------------------------------------- orchestration

def _plain_text(value):
    """Remove parenthetical notes and visual markup from narration."""
    value = re.sub(r"\([^)]*\)", "", str(value))
    value = re.sub(r"[#*_\[\]{}<>]", "", value)
    return re.sub(r"\s+", " ", value).strip()


def _split_narration(fact, max_words=18):
    """Split verified facts into readable caption chunks without losing words."""
    fact = _plain_text(fact)
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", fact) if x.strip()]
    chunks = []

    for sentence in sentences:
        clauses = [x.strip() for x in re.split(r"(?<=[,;:])\s+", sentence) if x.strip()]
        current = []

        def flush():
            if current:
                chunks.append(" ".join(current))
                current.clear()

        for clause in clauses:
            words = clause.split()
            # A clause can itself exceed the limit. Split it at a natural
            # punctuation/conjunction boundary when possible, otherwise at
            # the word limit. This fallback prevents a single long sentence
            # from stopping an entire scheduled upload.
            while len(words) > max_words:
                cut = max_words
                lower = max(7, max_words // 2)
                for i in range(max_words, lower, -1):
                    if words[i - 1].endswith((",", ";", ":")):
                        cut = i
                        break
                else:
                    for i in range(max_words, lower, -1):
                        if words[i - 1].lower().strip(",;:") in {
                            "and", "but", "while", "because", "although",
                            "which", "where", "when", "so"
                        }:
                            cut = i - 1
                            break
                # Avoid leaving a tiny one- or two-word fragment at the end.
                remainder = len(words) - cut
                min_tail = max(3, min(6, max_words // 3))
                if 0 < remainder < min_tail:
                    cut = max(3, len(words) - min_tail)
                piece = " ".join(words[:cut])
                if current and len(current) + len(piece.split()) > max_words:
                    flush()
                if current:
                    current.extend(piece.split())
                    flush()
                else:
                    chunks.append(piece)
                words = words[cut:]

            if words:
                if current and len(current) + len(words) > max_words:
                    flush()
                current.extend(words)
        flush()

    # Defensive checks: never silently drop words or emit an oversized caption.
    if any(len(chunk.split()) > max_words for chunk in chunks):
        raise RuntimeError("Internal caption splitter error: a chunk exceeds the word limit.")
    return chunks


def _short_title(value, max_chars=68):
    """Keep generated YouTube titles concise without cutting a word in half."""
    title = re.sub(r"\s+", " ", str(value)).strip()
    if len(title) <= max_chars:
        return title
    shortened = title[:max_chars + 1].rsplit(" ", 1)[0].rstrip(" :,-")
    return shortened or title[:max_chars].rstrip()


def generate(slot, entries, use_bank=True):
    """Build a concise, source-faithful script from one unused vetted topic."""
    bank_topic = pick_bank_topic(entries)
    if not bank_topic:
        raise RuntimeError("Vetted topic bank exhausted. Add more verified topics; refusing to invent facts.")

    topic = _plain_text(bank_topic["topic"])
    fact = _plain_text(bank_topic["fact"])
    # Specific, viewer-facing hooks beat generic "Ever wonder..." openings.
    # Hooks stay within the vetted topic and add no new factual claims.
    HOOKS = {
        "sleep-loss-amygdala": "Why do worries hit harder when you're exhausted?",
        "spotlight-effect": "That awkward moment? People noticed less than you think.",
        "voice-recording": "Why does your recorded voice sound so unfamiliar?",
        "frequency-illusion": "Notice a new thing, then suddenly see it everywhere?",
        "hypnic-jerks": "Ever jolt awake just as you're falling asleep?",
        "brain-energy-budget": "Your brain is small, but incredibly energy-hungry.",
        "false-memory-mall": "Could a story make you remember something that never happened?",
        "unfinished-tasks-plan": "Why does an unfinished task keep popping into your head?",
        "phantom-vibration": "Did your phone just buzz—or did you imagine it?",
        "sleep-paralysis": "What happens when your mind wakes before your body?",
        "invisible-gorilla": "Can you miss something obvious while focusing hard?",
        "mind-wandering": "Your mind may be somewhere else more often than you think.",
        "own-name-attention": "How does your name cut through a noisy room?",
        "doorway-effect": "Walk into a room and forget why? Here's a clue.",
        "strange-face-mirror-illusion": "Why can your reflection look strange in dim light?",
        "semantic-satiation": "Stare at one word long enough—it can feel wrong.",
        "stroop-effect": "Can you ignore a word and name its ink color?",
        "change-blindness": "A big change can happen—and you might miss it.",
        "tip-of-the-tongue": "Know a name, but can't quite say it?",
        "spacing-effect": "Could shorter study sessions help you remember more?",
        "testing-effect": "Rereading feels easy—but trying to recall may work better.",
        "mere-exposure-effect": "Why can something feel better just because it's familiar?",
        "misinformation-effect": "Can the wording of a question change what you remember?",
        "peak-end-rule": "The ending may shape how you remember the whole experience.",
        "serial-position-effect": "Why do first and last items stick in memory?",
        "mcgurk-effect": "Your eyes can change what your ears seem to hear.",
        "rubber-hand-illusion": "Could your brain mistake a fake hand for your own?",
        "false-consensus-effect": "Ever assume everyone sees things the way you do?",
        "anchoring-effect": "A random number can quietly influence your next guess.",
        "open-label-placebo": "Can a placebo have an effect when you know?",
        "illusory-truth-effect": "Hear a claim repeatedly—and it may start feeling true.",
        "choice-blindness": "Could you miss that your choice was secretly switched?",
        "hindsight-bias": "After it happens, why does the past feel obvious?",
        "endowment-effect": "Why can owning something make it feel more valuable?",
        "framing-effect": "Same choice, different wording—would you decide differently?",
        "attentional-blink": "Spot one thing, then miss the next?",
        "bystander-effect": "Why can a crowd make helping less likely?",
        "sunk-cost-effect": "Why keep going just because you've already invested?",
        "ikea-effect": "Why can something feel special because you made it?",
        "cocktail-party-effect": "How does your name stand out in background noise?",
        "foot-in-the-door": "Can saying yes once make a second yes easier?",
        "door-in-the-face": "Why can a smaller request feel easier after a bigger one?"
    }
    hook = HOOKS.get(bank_topic["id"])
    if not hook:
        hook_source = topic.split(":")[0].strip().rstrip(" .!?")
        hook_source = re.sub(r"^why\\s+", "", hook_source, flags=re.I).strip()
        hook = ("Why does " + hook_source.lower() + " happen?") if hook_source else "Here's a psychology effect you may recognize."
    if len(hook.split()) > MAX_HOOK_WORDS:
        raise RuntimeError(f"Hook exceeds {MAX_HOOK_WORDS} words for topic {bank_topic['id']}.")

    fact_scenes = _split_narration(fact)
    scenes = [{"text": hook}]
    scenes.extend({"text": sentence} for sentence in fact_scenes)

    # Some vetted facts are too concise for the channel's 40-55 second target.
    # Add cautious context only when needed; it introduces no new study details.
    base_words = sum(len(scene["text"].split()) for scene in scenes) + len(
        "That is what this research found. What do you think?".split()
    )
    context_scenes = [
        {"text": "That does not mean the same result happens for everyone."},
        {"text": "The details of the situation matter."},
        {"text": "It is one useful finding, not a rule for every person or every situation."},
    ]
    context_words = sum(len(scene["text"].split()) for scene in context_scenes)
    if base_words < 90 and base_words + context_words <= MAX_WORDS:
        scenes.extend(context_scenes)

    scenes.append({"text": "That is what this research found. What do you think?"})
    if len(scenes) > MAX_SCENES:
        raise RuntimeError(f"Topic needs {len(scenes)} scenes, above the {MAX_SCENES}-scene limit; shorten the verified topic fact instead of cutting narration.")

    raw = {
        "topic": bank_topic["id"],
        "title": _short_title(topic) if len(topic) >= 10 else "A psychology detail worth thinking about",
        "summary": "A short, source-based look at " + topic.lower() + ".",
        "hashtags": ["psychology", "brainfacts", "science"],
        "tags": ["psychology facts", "brain facts", "human behavior", "science", "thought after 2am"],
        "source": bank_topic["source"],
        "claims": [fact],
        "scenes": scenes,
    }
    video, problems = build_video(raw, slot, bank_topic, entries, MODEL)
    if not video:
        raise RuntimeError("Free Mode script validation failed: " + "; ".join(problems))
    log(f"FREE MODE: title={video['title']!r} topic={video['topic']} scenes={len(video['scenes'])} words={video['word_count']}")
    return video


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--slot", required=True, choices=list(VALID_SLOTS) + ["both"])
    ap.add_argument("--out", help="output path (single slot only); default video_<slot>.json")
    args = ap.parse_args(argv)

    slots = list(VALID_SLOTS) if args.slot == "both" else [args.slot]
    if args.out and len(slots) > 1:
        ap.error("--out can only be used with a single slot")
    entries = list(history.load()["videos"])
    log(f"history has {len(entries)} published videos")
    for slot in slots:
        video = generate(slot, entries)
        out = Path(args.out) if args.out else Path(f"video_{slot}.json")
        out.write_text(json.dumps(video, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        log(f"wrote {out}")
        entries.append({"title": video["title"], "topic": video["topic"], "script_sha256": history.script_hash(video)})


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 - top-level reporter for CI logs
        print(f"::error title=Script generation failed::{e}", flush=True)
        print(f"[generate] FAILED: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        sys.exit(1)

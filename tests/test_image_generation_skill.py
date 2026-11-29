"""Keep the offline FLUX.2 prompting guidance concise and discoverable."""

import re
from pathlib import Path

import pytest
import yaml

SKILLS = Path(__file__).resolve().parents[1] / "agent" / "skills"
CRAFT = "FLUX.2 prompting craft"


def read_skill(name):
    return (SKILLS / name / "SKILL.md").read_text(encoding="utf-8")


def test_image_generation_frontmatter_and_flux2_craft():
    skill = read_skill("image-generation")
    opening, frontmatter, body = skill.split("---\n", 2)
    assert opening == ""
    assert yaml.safe_load(frontmatter)["name"] == "image-generation"

    _, heading, section = body.partition(f"\n## {CRAFT} (`comfy-image-1`)\n")
    assert heading
    section = section.split("\n## ", 1)[0].strip()
    assert len(skill.splitlines()) <= 128
    assert len(skill) <= 9_800
    assert len(section.splitlines()) + 2 <= 42  # Heading and blank line.

    guidance = " ".join(section.split())
    for phrase in (
        "Subject first",
        "your exact prompt to the `qwen_3_4b` CLIP encoder without prompt upsampling",
        "natural prose, not comma-separated keyword lists",
        "with subject and action",
        "`Style: [style]. Mood: [mood].`",
        "Positive phrasing only",
        "there is no negative prompt",
        "Hex colours on named objects",
        "Fixed seed, one change",
        "compact JSON as prompt text",
        "`image 1`, `image 2`",
        "up to `image 4`",
        "not `@` mentions",
        "Put the base scene first as `image 1`",
        "one role: subject, asset/prop, setting or style",
        "interact and inherit lighting",
        "lit by the warm window light of image 1",
        "verbatim character description block",
        "approved anchor frame as `image 1`",
        'early in quotation marks, e.g. `"EXIT"`',
    ):
        assert phrase in guidance, f"Missing guidance: {phrase}"
    assert "@image1" not in skill
    assert not re.search(r"bbox|ref_image_\d+", section, re.IGNORECASE)


def test_flux2_single_reference_edit_names_target_change_and_preserved_details():
    guidance = " ".join(read_skill("image-generation").split())
    edit = guidance.split("**Single-reference edits.**", 1)[1].split("**", 1)[0]
    assert "one `reference_artifact_ids` entry" in edit
    assert "1. Name the exact target by position, size, colour or what it is next to" in edit
    assert "2. State what changes and into what" in edit
    assert (
        "3. List every major detail that must stay unchanged, such as framing, lighting, "
        "pose, facial identity, texture and background" in edit
    )


@pytest.mark.parametrize("name", ["storyboard", "hero-assets"])
def test_flux2_craft_is_cross_referenced(name):
    guidance = " ".join(read_skill(name).split())
    assert f"`image-generation` skill's {CRAFT}" in guidance

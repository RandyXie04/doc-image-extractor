import zipfile
from pathlib import Path

from src.utils.docx_style_profiles import (
    read_docx_character_styles,
    read_docx_style_profiles,
)


def test_template_style_profiles_expose_properties_needed_for_role_suggestions(tmp_path: Path):
    styles_xml = '''<?xml version="1.0" encoding="UTF-8"?>
    <w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:style w:type="paragraph" w:styleId="Heading1">
        <w:name w:val="章標題"/><w:outlineLvl w:val="0"/>
        <w:rPr><w:b/><w:sz w:val="36"/></w:rPr>
      </w:style>
      <w:style w:type="paragraph" w:styleId="Heading2">
        <w:name w:val="節標題"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr>
        <w:rPr><w:b/><w:sz w:val="30"/></w:rPr>
      </w:style>
      <w:style w:type="paragraph" w:styleId="BodyLike">
        <w:name w:val="正文備註"/><w:pPr><w:outlineLvl w:val="9"/></w:pPr>
        <w:rPr><w:sz w:val="21"/></w:rPr>
      </w:style>
      <w:style w:type="paragraph" w:styleId="Normal">
        <w:name w:val="內文"/><w:rPr><w:sz w:val="24"/></w:rPr>
      </w:style>
      <w:style w:type="character" w:styleId="Emphasis"><w:name w:val="強調"/></w:style>
    </w:styles>'''
    template = tmp_path / "styles.docx"
    with zipfile.ZipFile(template, "w") as archive:
        archive.writestr("word/styles.xml", styles_xml)

    profiles = read_docx_style_profiles(template)

    assert profiles == [
        {"name": "章標題", "outline_level": 1, "font_size_pt": 18.0, "bold": True},
        {"name": "節標題", "outline_level": 2, "font_size_pt": 15.0, "bold": True},
        {"name": "正文備註", "outline_level": None, "font_size_pt": 10.5, "bold": False},
        {"name": "內文", "outline_level": None, "font_size_pt": 12.0, "bold": False},
    ]


def test_read_docx_character_styles_filters_defaults_and_extracts_properties(tmp_path: Path):
    styles_xml = '''<?xml version="1.0" encoding="UTF-8"?>
    <w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:style w:type="paragraph" w:styleId="Normal">
        <w:name w:val="Normal"/>
      </w:style>
      <w:style w:type="character" w:styleId="a0">
        <w:name w:val="Default Paragraph Font"/>
      </w:style>
      <w:style w:type="character" w:styleId="KeywordTok">
        <w:name w:val="KeywordTok"/>
      </w:style>
      <w:style w:type="character" w:styleId="affc">
        <w:name w:val="上標 字元"/>
        <w:rPr><w:vertAlign w:val="superscript"/></w:rPr>
      </w:style>
      <w:style w:type="character" w:styleId="affe">
        <w:name w:val="下標 字元"/>
        <w:rPr><w:vertAlign w:val="subscript"/></w:rPr>
      </w:style>
      <w:style w:type="character" w:styleId="afff1">
        <w:name w:val="英文斜體"/>
        <w:rPr><w:i/></w:rPr>
      </w:style>
      <w:style w:type="character" w:styleId="afff2">
        <w:name w:val="非斜體字元"/>
        <w:rPr><w:i w:val="0"/></w:rPr>
      </w:style>
    </w:styles>'''
    template = tmp_path / "char_styles.docx"
    with zipfile.ZipFile(template, "w") as archive:
        archive.writestr("word/styles.xml", styles_xml)

    char_styles = read_docx_character_styles(template)

    assert char_styles == [
        {"style_id": "affc", "name": "上標 字元", "is_italic": False, "vert_align": "superscript"},
        {"style_id": "affe", "name": "下標 字元", "is_italic": False, "vert_align": "subscript"},
        {"style_id": "afff1", "name": "英文斜體", "is_italic": True, "vert_align": None},
        {"style_id": "afff2", "name": "非斜體字元", "is_italic": False, "vert_align": None},
    ]

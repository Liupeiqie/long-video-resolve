"""Shared names for HeyGen returns, fine timelines, and final exports."""
import re

from course_plan import require, safe


def language_label(language):
    return '蒙语' if language == '蒙古语' else safe(language)


def fine_prefix(course, language):
    return safe(f"{course['course']}{course['content']}_{language_label(language)}")


def _hyphen_stem(course, language, content):
    return safe(f"{course['course']}{content}-{language_label(language)}")


def compatible_delivery_prefixes(course, language):
    # Accept prior approved spelling only; its existing plan/authorization stays immutable.
    return {fine_prefix(course,language), _hyphen_stem(course,language,course['content']),
            safe(f"{course['course']}{course['content']}_{language}")}


def fine_process_title(course, language):
    return fine_prefix(course, language) + ' 过程'


def compatible_process_titles(course, language):
    content = re.sub(r'\d+$', '', course['content'])
    prefixes=compatible_delivery_prefixes(course,language)
    prefixes.update(safe(f"{course['course']}{content}_{label}") for label in {language, language_label(language)})
    return {name+' 过程' for name in prefixes}


def return_stem(course, language, ordinal, total):
    require(type(ordinal) is int and type(total) is int and 1 <= ordinal <= total, '回片段号或总段数无效')
    content = safe(course['content'])
    if total > 1:
        # An existing content number identifies a different source, not an upload part.
        content += f'-分段{ordinal:02d}' if re.search(r'\d$', content) else str(ordinal)
    return _hyphen_stem(course, language, content)

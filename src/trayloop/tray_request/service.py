from dataclasses import replace

from .contracts import SearchTerms
from .rewrite import expand, extract_focus, signed_terms
from ..primitives import Problem, key


CARRY_QUERIES = frozenset({'', '呢', '那这个呢', '还有呢', '同前', '同一项', 'what about it'})


def is_carry_query(query):
    return isinstance(query, str) and query.casefold() in CARRY_QUERIES


def prepare(frame, edition, previous=None):
    back = frame.follows
    query = frame.question
    if back == frame.request:
        raise Problem('SELF_REFERENCE','follows',409)
    if back is not None and previous is None:
        raise Problem('UNKNOWN_PREVIOUS_REQUEST','follows',404)
    if back is not None and previous['edition']>edition.number:
        raise Problem('FOLLOW_UP_EDITION_MISMATCH','follows',409)
    use_prior = back is not None and is_carry_query(query)
    effective = previous['question'] if use_prior else query
    if not effective:
        raise Problem('EMPTY_SEARCH','query')
    facts = dict(frame.facts)
    if use_prior and previous is not None and previous.get('root_facts'):
        # 没重报盘数就照原申请核算：root facts are the baseline, the follow-up's
        # own facts only override the fields the dispatcher re-reported.
        facts = {**previous['root_facts'], **facts}
    frame = replace(frame, facts=facts)
    without_facts, request_options = extract_focus(effective, frame.facts)
    locality = key(request_options.get('locale','any'),'locale')
    text, offsets = expand(without_facts,edition.aliases,locality,frame.at)
    add,remove = signed_terms(text)
    return SearchTerms(original=effective,changed=text,edition=edition.number,stamp=edition.stamp,
                       positive=add,excluded=remove,rewrites=offsets,carried=use_prior,facts=request_options)

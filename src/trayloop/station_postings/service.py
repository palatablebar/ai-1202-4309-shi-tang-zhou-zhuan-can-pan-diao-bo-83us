from functools import lru_cache
from .contracts import Hit, Retrieval, visible_listing
from .postings import Postings, domain_lane, rank_fuse
from ..primitives import Problem, decode, stable


@lru_cache(maxsize=12)
def searchable_entries(effective, data):
    return Postings(decode(data))


class SearchRun:
    def __init__(self, piece, request, conditions, scope_groups=None, excluded=None):
        self.selector = conditions
        excluded_keys = frozenset(excluded or ())
        groups = frozenset(scope_groups) if scope_groups is not None else None
        scoped = []
        for code, entry in piece.rows.items():
            if code in excluded_keys:
                # 已经推荐过的站不占后续结果的名额：在进入任何召回通道前移除。
                continue
            if groups is not None and entry.get('group') not in groups:
                # 续查范围仍是原申请的片区，当前词典的新释义不得把外片区候选带入。
                continue
            if visible_listing(entry,request.actor,request.at,conditions.states.get(code)):
                scoped.append(entry)
        self.scope = sorted(scoped,key=lambda row:row['key'])
        self.snapshot = piece
        self.query_cap = max(16,request.size*4)

    def for_terms(self, query):
        if not self.scope or not query.positive:
            return (), {'lexical':0,'exact':0,'domain':0}
        lookup = searchable_entries(self.snapshot.stamp,stable(self.scope))
        allowed = lookup.eligible(query.excluded)
        scores = {kind:fn(query.positive,allowed) for kind,fn in [('lexical',lookup.lexical),('exact',lookup.secondary)]}
        active = {*scores['lexical'],*scores['exact']}
        scores['domain'] = domain_lane(lookup,query,active)
        ranks = rank_fuse(scores,self.query_cap)
        marked = tuple(Hit(lookup.documents[name],score,methods,lookup.matched(name,query.positive),self.snapshot.number)
                       for name,(score,methods) in sorted(ranks.items(),key=lambda entry:(-entry[1][0],entry[0])))
        return marked,{kind:len(rows) for kind,rows in scores.items()}


def retrieve(intent, edition, frame, live, *, scope_groups=None, excluded=None):
    if not intent.edition == edition.number == live.edition or intent.stamp!=edition.stamp:
        raise Problem('RETRIEVAL_VERSION_CHANGED',status=409)
    started = SearchRun(edition,frame,live,scope_groups=scope_groups,excluded=excluded)
    matches,sizes = started.for_terms(intent)
    return Retrieval(edition.number,edition.stamp,matches,len(started.scope),sizes)

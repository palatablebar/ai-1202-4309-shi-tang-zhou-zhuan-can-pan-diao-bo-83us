from collections import Counter

from .present import render
from ..primitives import Problem, decode, fingerprint, stable


CONTEXT_COLUMNS = ('edition', 'signal_head', 'question', 'input_stamp')


def stored(connection, owner, request):
    packet = connection.execute('SELECT * FROM served_requests WHERE owner = ? AND request_id = ?',(owner,request)).fetchone()
    if packet is None:
        return None
    attrs = {key:packet[key] for key in CONTEXT_COLUMNS}
    attrs['result'] = decode(packet['response'])
    attrs['context'] = decode(packet['context']) if packet['context'] else None
    return attrs


def guard(connection, owner, request, message):
    digest = fingerprint(message)
    receipt = stored(connection,owner,request)
    if receipt is not None:
        original = receipt['input_stamp']
        if original != digest:
            raise Problem('REQUEST_ID_CONFLICT','request',409)
    return receipt,digest


def build_context(frame, result, previous_context=None):
    """Immutable application context carried by a receipt.

    The scope of an application is the set of 片区 (`group`) represented by the
    stations actually recommended in its batch.  Recommended keys are merged with
    any earlier issuance of the same id so a re-authorization retry can never
    erase stations the dispatcher already saw.
    """
    context = {
        'parent': frame.follows,
        'facts': dict(frame.facts),
        'groups': sorted({row['group'] for row in result['rows'] if row.get('group')}),
        'recommended': [row['key'] for row in result['rows']],
    }
    if previous_context:
        context['groups'] = sorted(set(context['groups']) | set(previous_context.get('groups', ())))
        merged = []
        for identifier in (*previous_context.get('recommended', ()), *context['recommended']):
            if identifier not in merged:
                merged.append(identifier)
        context['recommended'] = merged
    return context


def issue(connection, original, owner, stamp, frame, terms, retrieval, policy, continuation=None):
    view = render(frame,terms,retrieval,policy,continuation)
    result = view.summary()
    compact = stable(result)
    context = build_context(frame, result, original.get('context') if original is not None else None)
    context_stamp = stable(context)
    lookup = {'edition':view.edition,'signal':view.signal_head,'question':terms.original,'response':compact,
              'owner':owner,'request':view.request,'stamp':stamp,'context':context_stamp}
    if original is not None:
        if stable(original['result']) == compact:
            return result
        sql = '''UPDATE served_requests SET edition=:edition,signal_head=:signal,question=:question,response=:response,
                  context=:context
                  WHERE owner=:owner AND request_id=:request AND input_stamp=:stamp'''
    else:
        sql = '''INSERT INTO served_requests (owner,request_id,input_stamp,edition,signal_head,question,response,context)
                 VALUES (:owner,:request,:stamp,:edition,:signal,:question,:response,:context)'''
    written = connection.execute(sql,lookup)
    if written.rowcount != 1:
        raise Problem('REQUEST_ID_CONFLICT','request',409)
    return result


def previous(connection, actor, follows):
    """Load the pointed request together with its whole follows chain.

    Returns the immediate parent's edition/question (the query-understanding
    stage only needs those), plus the root application's original facts and
    片区 scope and every station already recommended anywhere on the chain.
    """
    saved = stored(connection,actor,follows) if follows else None
    if saved is None:
        return None
    chain = []
    cursor = follows
    seen = set()
    while cursor and cursor not in seen:
        seen.add(cursor)
        node = stored(connection,actor,cursor)
        if node is None:
            break
        chain.append(node)
        cursor = (node.get('context') or {}).get('parent')
    root = chain[-1] if chain else saved
    root_context = root.get('context') or {}
    excluded = []
    for node in chain:
        node_context = node.get('context') or {}
        for identifier in (*node_context.get('recommended', ()),
                           *(row['key'] for row in node['result'].get('rows', ()))):
            if identifier not in excluded:
                excluded.append(identifier)
    return {
        'edition': saved['edition'],
        'question': saved['question'],
        'root_question': root['question'],
        'root_facts': root_context.get('facts') or {},
        'root_groups': tuple(root_context.get('groups') or ()),
        'excluded_keys': tuple(excluded),
        'chain_depth': len(chain),
    }


def reconcile(connection, capacity=150):
    recent = connection.execute("SELECT response FROM served_requests ORDER BY rowid DESC LIMIT ?",(capacity,))
    receipts = tuple(decode(row[0]) for row in recent)
    reasons = Counter()
    for receipt in receipts:
        counts = receipt['metrics']
        if counts['considered'] != counts['eligible'] + counts['withheld']:
            raise RuntimeError('stored disposition does not reconcile')
        reasons.update(receipt['filters'])
    return {'recent_receipts':len(receipts),'outcomes':dict(Counter(r['status'] for r in receipts)),
            'by_edition':dict(Counter(str(r['edition']) for r in receipts)),
            'observed_signal_head':max((r['signal_head'] for r in receipts),default=0),
            'uncovered':sum(not r['metrics']['query_coverage'] for r in receipts),
            'reason_totals':dict(reasons),'return_plan':inspect_tray_dispatch(receipts)}


def inspect_tray_dispatch(receipts):
    from collections import Counter

    evidence_sources = Counter()
    by_station = {}
    for order in receipts:
        for transfer in order['rows']:
            dispatch = transfer['details']
            evidence_sources[dispatch['rate_source']] += 1
            key = transfer['key']
            floor = dispatch['available']-dispatch['committed']
            previous = by_station.get(key, floor)
            by_station[key] = min(previous, floor)
    return {'capacity_basis_counts': dict(evidence_sources), 'lowest_remaining_pieces': by_station,
            'insufficient_capacity_estimates': sum(order['filters'].get('CAPACITY_SHORT',0) for order in receipts)}

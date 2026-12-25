"""Prepare one daily product review off the UI thread, using frozen result references."""
import copy
from collections import Counter
from dataclasses import dataclass

import daily_exclusions as exclusions
import final_list_insights as insights
from final_list_filters import category
import new_product_focus
import preissue
import result_semantics as sem
from draft_review import DraftReview
from export_progress import RowProgress
from runtime_support import checkpoint
from scheduled_snapshots import OrderedResults, Results, subset
from store_consumables import GROUP as CONSUMABLES, is_row as is_consumable


ROLLUP_KEYS = ('items', 'units', 'coverage_value', 'coverage_daily', 'covered', 'coverage_rows', 'coverage_no_sales', 'risk')


def result_token(results, store):
    if isinstance(results, Results) and store not in results.overrides:
        return results.refs.get(store)
    if isinstance(results, OrderedResults):
        return result_token(results.checked if store in results.checked else results.remaining, store)
    return id(results.get(store))


def captured_results(results, codes):
    if isinstance(results, OrderedResults):
        direct = [s for s in codes if s in results.checked]
        other = [s for s in codes if s not in results.checked]
        return OrderedResults(tuple(codes), captured_results(results.checked, direct),
                              captured_results(results.remaining, other))
    return subset(results, codes)


def positive_center_quantity(basis, decision):
    return basis.center and decision.quantity is not None and decision.quantity > 0


def change_rollup(values, basis, decision, blocked, sign):
    if basis.center:
        if positive_center_quantity(basis, decision):
            values['items'] += sign
            values['units'] += sign * decision.quantity
        values['coverage_rows'] += sign
        if not blocked and basis.price is not None:
            if decision.days is not None:
                values['covered'] += sign
                values['coverage_value'] += sign * decision.held * basis.price
                values['coverage_daily'] += sign * basis.daily * basis.price
            elif basis.no_sales and decision.held is not None:
                values['coverage_no_sales'] += sign
    if decision.risks:
        values['risk'] += sign


def review_groups(view, row, basis, block, *, invalid=False, formal=False, confirmed=False):
    if CONSUMABLES in view.flags:
        return view.flags
    if 'excluded' in view.flags:
        reasons = row.get('_meta', {}).get('admission', {}).get('reasons', ())
        if any('待核' in reason or '待补' in reason for reason in reasons):
            return view.flags.union(('review_scope',))
        return view.flags
    groups = set(view.flags)
    review = bool(view.risks or formal)
    blocked = invalid or bool(block and basis.work and row.get('_source') != '地采商品')
    if review or blocked:
        groups.add('risk')
    if blocked:
        groups.add('execution_blocked')
    elif review and not confirmed:
        groups.add('business_review')
    elif 'planned' in groups and not review:
        groups.add('planned_clear')
    admission = row.get('_meta', {}).get('admission', {})
    needs_admission_review = any('待核' in reason or '待补' in reason for reason in admission.get('reasons', ()))
    # Keep the original review selection available for bulk edits. A covered
    # item on its own is informative and must not inflate risk counters.
    if groups.intersection(('planned', 'execution_blocked', 'business_review', 'inbound_covered')) or needs_admission_review:
        groups.add('review_scope')
    return frozenset(groups)


@dataclass(slots=True)
class PreparedRows:
    results: dict
    entries: list
    edits: dict
    lists: dict
    searches: list
    blocks: list
    automatic_values: list
    positions: dict
    money: DraftReview
    basis: list
    decisions: list
    rollups: dict
    planned_by_store: dict
    groups: list
    group_counts: dict
    warehouses: tuple
    categories: dict


def prepare_rows(results, drafts, focus=None, *, focused=None, focus_known=False, progress=lambda _:None, cancel=None):
    from review_filters import search_text

    checkpoint(cancel)
    results = dict(results)
    if focused is None:
        focused, focus_known = new_product_focus.members(focus), focus is not None
    edits = {}
    lists = {}
    for store, result in results.items():
        checkpoint(cancel)
        draft = drafts.get(store)
        edits[store] = copy.deepcopy(draft['edits']) if draft is not None and 'edits' in draft else preissue.requests(result)
        if edits[store]:
            for row in result['rows']:
                edit = edits[store].get(row['E'])
                if edit is not None and (is_consumable(row) or preissue.product_block(row)
                                         or (edit.get('batch_skip') and preissue.blocked(row))):
                    del edits[store][row['E']]
        lists[store] = copy.deepcopy((draft or {}).get('lists', result.get('preissue', {}).get('lists', {})))
    entries = [(store, row) for store, result in results.items() for row in result['rows']]
    progress(RowProgress('准备内部金额与正式改量依据', 0, len(entries)))
    money = DraftReview(results, edits, lists, cancel)
    searches, blocks, automatic, basis, decisions, groups = [], [], [], [], [], []
    rollups = {store: dict.fromkeys(ROLLUP_KEYS, 0) for store in results}
    planned_by_store = {store: {} for store in results}
    counts = {store: Counter() for store in results}
    positions = {}
    warehouses = {}
    facets = {'categories': set(), 'profiles': set(), 'tags': set()}
    for i, (store, row) in enumerate(entries):
        if i % 256 == 0:
            checkpoint(cancel)
            if i % 2048 == 0:
                progress(RowProgress('准备商品决策与审核分组', i, len(entries)))
        sku = row['E']
        key = store, sku
        positions[key] = i
        if row.get('AU'):
            warehouses[row['AU']] = None
        facets['tags'].update(exclusions.tag_choices(row))
        facets['categories'].add(category(row, False))
        facets['profiles'].add(category(row, True))
        searches.append(search_text(row, store + ' ' + results[store]['store_name']))
        block = preissue.blocked(row)
        blocks.append(block)
        auto = 0 if is_consumable(row) else row.get('_preissue', {}).get('automatic_quantity', sem.order_quantity(row))
        automatic.append(auto)
        fact = insights.make_basis(results[store], row, money.rows[key], focused, focus_known, block)
        basis.append(fact)
        edit = edits[store].get(sku, {})
        choice = insights.decision(fact, row, edit.get('quantity', auto), edit, block)
        decisions.append(choice)
        change_rollup(rollups[store], fact, choice, block, 1)
        if positive_center_quantity(fact, choice):
            planned_by_store[store][sku] = row.get('AU')
        row_groups = review_groups(choice, row, fact, block)
        groups.append(row_groups)
        counts[store].update(row_groups)
    checkpoint(cancel)
    progress(RowProgress('商品决策资料已就绪', len(entries), len(entries)))
    return PreparedRows(results, entries, edits, lists, searches, blocks, automatic, positions, money, basis,
                        decisions, rollups, planned_by_store, groups, counts, tuple(warehouses), facets)

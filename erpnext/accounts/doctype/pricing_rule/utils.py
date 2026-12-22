# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# MIT License. See license.txt

# For license information, please see license.txt

from __future__ import unicode_literals

import copy
import datetime
import json

import frappe
from frappe import _, bold
from frappe.utils import (
	cint,
	flt,
	fmt_money,
	get_datetime,
	get_link_to_form,
	get_time,
	getdate,
	nowdate,
	nowtime,
	today,
)

from erpnext.setup.doctype.item_group.item_group import get_child_item_groups
from erpnext.stock.doctype.warehouse.warehouse import get_child_warehouses
from erpnext.stock.get_item_details import get_conversion_factor

class MultiplePricingRuleConflict(frappe.ValidationError): pass

apply_on_table = {
	'Item Code': 'items',
	'Item Group': 'item_groups',
	'Brand': 'brands'
}

def get_pricing_rules(args, doc=None):
	pricing_rules = []
	values =  {}

	for apply_on in ['Item Code', 'Item Group', 'Brand']:
		pricing_rules.extend(_get_pricing_rules(apply_on, args, values))
		if pricing_rules and not apply_multiple_pricing_rules(pricing_rules):
			break

	rules = []

	pricing_rules = filter_pricing_rule_based_on_condition(pricing_rules, doc)

	if not pricing_rules: return []

	if apply_multiple_pricing_rules(pricing_rules):
		pricing_rules = sorted_by_priority(pricing_rules, args, doc)
		for pricing_rule in pricing_rules:
			if isinstance(pricing_rule, list):
				rules.extend(pricing_rule)
			else:
				rules.append(pricing_rule)
	else:
		pricing_rule = filter_pricing_rules(args, pricing_rules, doc)
		if pricing_rule:
			rules.append(pricing_rule)

	return rules

def sorted_by_priority(pricing_rules, args, doc=None):
	# If more than one pricing rules, then sort by priority
	pricing_rules_list = []
	pricing_rule_dict = {}

	for pricing_rule in pricing_rules:
		pricing_rule = filter_pricing_rules(args, pricing_rule, doc)
		if pricing_rule:
			if not pricing_rule.get('priority'):
				pricing_rule['priority'] = 1

			if pricing_rule.get('apply_multiple_pricing_rules'):
				pricing_rule_dict.setdefault(cint(pricing_rule.get("priority")), []).append(pricing_rule)

	for key in sorted(pricing_rule_dict):
		pricing_rules_list.extend(pricing_rule_dict.get(key))

	return pricing_rules_list or pricing_rules

def filter_pricing_rule_based_on_condition(pricing_rules, doc=None):
	filtered_pricing_rules = []
	if doc:
		for pricing_rule in pricing_rules:
			if pricing_rule.condition:
				try:
					if frappe.safe_eval(pricing_rule.condition, None, doc.as_dict()):
						filtered_pricing_rules.append(pricing_rule)
				except Exception:
					pass
			else:
				filtered_pricing_rules.append(pricing_rule)
	else:
		filtered_pricing_rules = pricing_rules

	return filtered_pricing_rules

def _get_pricing_rules(apply_on, args, values):
	from cstm_erpnext.custom_selling.page.easy_pos_plus.easy_pos_plus import get_pr_usage_count

	apply_on_field = frappe.scrub(apply_on)

	if not args.get(apply_on_field): return []

	child_doc = '`tabPricing Rule {0}`'.format(apply_on)

	conditions = item_variant_condition = item_conditions = ""
	values[apply_on_field] = args.get(apply_on_field)
	if apply_on_field in ['item_code', 'brand']:
		item_conditions = "{child_doc}.{apply_on_field}= %({apply_on_field})s".format(child_doc=child_doc,
			apply_on_field = apply_on_field)

		if apply_on_field == 'item_code':
			if "variant_of" not in args:
				args.variant_of = frappe.get_cached_value("Item", args.item_code, "variant_of")

			if args.variant_of:
				item_variant_condition = ' or {child_doc}.item_code=%(variant_of)s '.format(child_doc=child_doc)
				values['variant_of'] = args.variant_of
	elif apply_on_field == 'item_group':
		item_conditions = _get_tree_conditions(args, "Item Group", child_doc, False)

	conditions += get_other_conditions(conditions, values, args)
	warehouse_conditions = _get_tree_conditions(args, "Warehouse", '`tabPricing Rule`')
	if warehouse_conditions:
		warehouse_conditions = " and {0}".format(warehouse_conditions)

	if not args.price_list: args.price_list = None

	conditions += " and ifnull(`tabPricing Rule`.for_price_list, '') in (%(price_list)s, '')"
	values["price_list"] = args.get("price_list")

	if apply_on != 'Transaction':
		# conditions += " and {child_doc}.uom = {uom}".format(child_doc=child_doc, uom=frappe.db.escape(args.get('uom')))
		conditions += " and ({child_doc}.uom = {uom} or `tabPricing Rule`.other_uom = {uom})".format(
			child_doc=child_doc,
			uom=frappe.db.escape(args.get("uom"))
		)

	pricing_rules = frappe.db.sql("""select `tabPricing Rule`.*,
			{child_doc}.{apply_on_field}, {child_doc}.uom
		from `tabPricing Rule`, {child_doc}
		where ({item_conditions} or (`tabPricing Rule`.apply_rule_on_other is not null
			and `tabPricing Rule`.{apply_on_other_field}=%({apply_on_field})s) {item_variant_condition})
			and {child_doc}.parent = `tabPricing Rule`.name
			and `tabPricing Rule`.disable = 0 and
			`tabPricing Rule`.{transaction_type} = 1 {warehouse_cond} {conditions}
		order by `tabPricing Rule`.priority desc,
			`tabPricing Rule`.name desc""".format(
			child_doc = child_doc,
			apply_on_field = apply_on_field,
			item_conditions = item_conditions,
			item_variant_condition = item_variant_condition,
			transaction_type = args.transaction_type,
			warehouse_cond = warehouse_conditions,
			apply_on_other_field = "other_{0}".format(apply_on_field),
			conditions = conditions), values, as_dict=1) or []

	# the SQL above filters on the validity dates only; the time of day is applied here,
	# in whichever of the two modes each rule asks for (see is_pricing_rule_active_at)
	pricing_rules = filter_pricing_rules_for_time(pricing_rules, args)

	# dont not apply rule for the main item in pricing rule for POS Page, this will be managed from POS Page
	if len(pricing_rules) >= 1:
		pr_r = pricing_rules[0]
		usable_count_ok = 1
		remove_pricing_rule = 0
		is_usable_pricing_rule = cint(pr_r.get("usable_count", 0))
		useable_by = pr_r.get("useable_by")
		allowed_usable_count = pr_r.get("max_qty", 0) if useable_by == "Max QTY" else is_usable_pricing_rule

		if pr_r.get('apply_rule_on_other', None):
			if pr_r.get(apply_on_field) == args.get(apply_on_field) or args.get('parenttype') == 'POS Invoice':
				remove_pricing_rule = 1

		if (is_usable_pricing_rule > 0 or pr_r.get('app_users_only', 0)) and args.get('parenttype') == 'POS Invoice':
			if is_usable_pricing_rule > 0:
				if args.get('customer'):
					used_count = get_pr_usage_count(pr_r.get("name"), args.get('customer'), args.get('item_code'), args.get('uom'))
					if used_count >= allowed_usable_count:
						remove_pricing_rule = 1
						usable_count_ok = 0
				else:
					remove_pricing_rule = 1

			if pr_r.get('app_users_only', 0):
				if not usable_count_ok or not cint(args.get('from_app_user', 0)):
					remove_pricing_rule = 1

		if remove_pricing_rule:
			pricing_rules = []

	return pricing_rules

def apply_multiple_pricing_rules(pricing_rules):
	apply_multiple_rule = [d.apply_multiple_pricing_rules
		for d in pricing_rules if d.apply_multiple_pricing_rules]

	if not apply_multiple_rule: return False

	return True

def _get_tree_conditions(args, parenttype, table, allow_blank=True):
	field = frappe.scrub(parenttype)
	condition = ""
	if args.get(field):
		if not frappe.flags.tree_conditions:
			frappe.flags.tree_conditions = {}
		key = (parenttype, args.get(field))
		if key in frappe.flags.tree_conditions:
			return frappe.flags.tree_conditions[key]

		try:
			lft, rgt = frappe.db.get_value(parenttype, args.get(field), ["lft", "rgt"])
		except TypeError:
			frappe.throw(_("Invalid {0}").format(args.get(field)))

		parent_groups = frappe.db.sql_list("""select name from `tab%s`
			where lft<=%s and rgt>=%s""" % (parenttype, '%s', '%s'), (lft, rgt))

		if parenttype in ["Customer Group", "Item Group", "Territory"]:
			parent_field = "parent_{0}".format(frappe.scrub(parenttype))
			root_name = frappe.db.get_list(parenttype,
				{"is_group": 1, parent_field: ("is", "not set")}, "name", as_list=1, ignore_permissions=True)

			if root_name and root_name[0][0]:
				parent_groups.append(root_name[0][0])

		if parent_groups:
			if allow_blank: parent_groups.append('')
			condition = "ifnull({table}.{field}, '') in ({parent_groups})".format(
				table=table,
				field=field,
				parent_groups=", ".join(frappe.db.escape(d) for d in parent_groups)
			)

			frappe.flags.tree_conditions[key] = condition
	return condition

def get_other_conditions(conditions, values, args):
	for field in ["company", "customer", "supplier", "campaign", "sales_partner"]:
		if args.get(field):
			conditions += " and ifnull(`tabPricing Rule`.{0}, '') in (%({1})s, '')".format(field, field)
			values[field] = args.get(field)
		else:
			conditions += " and ifnull(`tabPricing Rule`.{0}, '') = ''".format(field)

	for parenttype in ["Customer Group", "Territory", "Supplier Group"]:
		group_condition = _get_tree_conditions(args, parenttype, '`tabPricing Rule`')
		if group_condition:
			conditions += " and " + group_condition

	if args.get("transaction_date"):
		conditions += """ and %(transaction_date)s between ifnull(`tabPricing Rule`.valid_from, '2000-01-01')
			and ifnull(`tabPricing Rule`.valid_upto, '2500-12-31')"""
		values['transaction_date'] = args.get('transaction_date')

	return conditions

def is_time_set(value):
	# 00:00:00 arrives from the database as timedelta(0), which is falsy but is a real value
	return value is not None and value != ""

def seconds_since_midnight(value):
	time_value = get_time(value)
	return (time_value.hour * 3600) + (time_value.minute * 60) + time_value.second

def is_within_time_window(from_time, to_time, current_time):
	"""Working Hours Mode, the hours half: does the daily From Time / To Time window cover `current_time`?

	Only the time of day is compared, so the window repeats on every day the rule is
	valid (is_within_date_range is the days half). Both fields blank means all day. A
	To Time earlier than the From Time reads as a window crossing midnight (22:00 -> 06:00
	is live from 22:00 until midnight and again until 06:00), and a To Time equal to the
	From Time reads as all day -- the only other reading is a window one second long,
	which would leave the rule silently never firing.
	"""
	from_set, to_set = is_time_set(from_time), is_time_set(to_time)

	if not from_set and not to_set:
		return True

	now = seconds_since_midnight(current_time)

	if from_set and to_set:
		start, end = seconds_since_midnight(from_time), seconds_since_midnight(to_time)

		if start == end:
			return True

		if start < end:
			return start <= now <= end

		return now >= start or now <= end

	if from_set:
		return now >= seconds_since_midnight(from_time)

	return now <= seconds_since_midnight(to_time)

def is_within_date_range(valid_from, valid_upto, current_date):
	"""Working Hours Mode, the days half: is `current_date` one of the rule's valid days?

	A blank bound is open, the same reading the selection query gives the two dates.
	"""
	current_date = getdate(current_date)

	if valid_from and current_date < getdate(valid_from):
		return False

	if valid_upto and current_date > getdate(valid_upto):
		return False

	return True

def get_validity_start(valid_from, from_time):
	"""Continuous mode: the one moment a rule starts, or None when its start is open."""
	if not valid_from:
		return None

	start_time = get_time(from_time) if is_time_set(from_time) else datetime.time.min
	return datetime.datetime.combine(getdate(valid_from), start_time)

def get_validity_end(valid_upto, to_time):
	"""Continuous mode: the one moment a rule ends, or None when its end is open."""
	if not valid_upto:
		return None

	end_time = get_time(to_time) if is_time_set(to_time) else datetime.time.max
	return datetime.datetime.combine(getdate(valid_upto), end_time)

def is_within_datetime_range(valid_from, from_time, valid_upto, to_time, current_datetime):
	"""Continuous mode: does the one stretch from Valid From + From Time to Valid Upto + To Time cover `current_datetime`?

	The dates and times form a single start and a single end moment, and the rule is
	live for everything in between -- midnight included, however many days it spans.
	Both boundaries are inclusive. A blank From Time means the start of the Valid From
	day and a blank To Time the end of the Valid Upto day, which is how the dates alone
	have always read. A blank date leaves that end open; a time without its date has
	nothing to attach to and is ignored (the form refuses to save a rule like that).
	"""
	current_datetime = get_datetime(current_datetime)

	start = get_validity_start(valid_from, from_time)
	if start and current_datetime < start:
		return False

	end = get_validity_end(valid_upto, to_time)
	if end and current_datetime > end:
		return False

	return True

def uses_daily_time_restriction(rule):
	"""Which reading of From Time / To Time a Pricing Rule asks for.

	Working Hours Mode (use_daily_time_restriction) checked: Valid From / Valid Upto
	decide the days and From Time / To Time the hours within each of those days.
	Unchecked: date + time form one continuous range. A row that does not carry the
	flag at all comes from a query, or a schema, that predates it -- daily hours was the
	only behaviour then, so that is what such a row keeps, rather than the continuous
	reading that would silently stretch a happy-hour rule across every night in its
	date range.
	"""
	value = rule.get("use_daily_time_restriction")
	if value is None:
		return True

	return bool(cint(value))

def is_pricing_rule_active_at(rule, moment):
	"""Is the rule live at `moment`, in whichever of the two modes it asks for?

	This is the one place the two readings of Valid From / Valid Upto / From Time /
	To Time meet; every selection path (item pricing, transaction-level rules, the
	Item Board) goes through it.
	"""
	moment = get_datetime(moment)

	if uses_daily_time_restriction(rule):
		return (is_within_date_range(rule.get("valid_from"), rule.get("valid_upto"), moment.date())
			and is_within_time_window(rule.get("from_time"), rule.get("to_time"), moment.time()))

	return is_within_datetime_range(rule.get("valid_from"), rule.get("from_time"),
		rule.get("valid_upto"), rule.get("to_time"), moment)

def get_transaction_date(args, doc=None):
	"""Date a Pricing Rule's validity is measured against.

	The transaction's own date where it has one (the controllers copy posting_date
	into transaction_date, but a caller may hand over either), the server date otherwise.
	"""
	for source in (args, doc):
		if source is None:
			continue

		for fieldname in ("transaction_date", "posting_date"):
			value = source.get(fieldname)
			if value:
				return value

	return nowdate()

def get_transaction_time(args, doc=None):
	"""Time of day a Pricing Rule's validity is measured against.

	Documents carrying their own posting time are judged by it, so re-saving a
	backdated invoice is not priced at the clock time of the edit. Quotations and
	orders only have a date, so they fall back to the server time.
	"""
	for source in (args, doc):
		if source is None:
			continue

		for fieldname in ("transaction_time", "posting_time"):
			value = source.get(fieldname)
			if is_time_set(value):
				return value

	return nowtime()

def get_transaction_datetime(args, doc=None):
	"""The moment a Pricing Rule's validity is measured against: transaction date and time joined.

	Both halves are naive values in the system time zone -- posting dates and times are
	stored that way, and nowdate / nowtime are read that way -- so they combine without
	any conversion.
	"""
	return datetime.datetime.combine(
		getdate(get_transaction_date(args, doc)),
		get_time(get_transaction_time(args, doc)))

def filter_pricing_rules_for_time(pricing_rules, args, doc=None):
	"""Drop rules that are not live at the transaction's moment, each in the mode it asks for."""
	if not pricing_rules:
		return pricing_rules

	moment = get_transaction_datetime(args, doc)

	return [rule for rule in pricing_rules if is_pricing_rule_active_at(rule, moment)]

def filter_pricing_rules(args, pricing_rules, doc=None):
	if not isinstance(pricing_rules, list):
		pricing_rules = [pricing_rules]

	original_pricing_rule = copy.copy(pricing_rules)

	# filter for qty
	if pricing_rules:
		stock_qty = flt(args.get('stock_qty'))
		amount = flt(args.get('price_list_rate')) * flt(args.get('qty'))

		if pricing_rules[0].apply_rule_on_other:
			field = frappe.scrub(pricing_rules[0].apply_rule_on_other)

			if (field and pricing_rules[0].get('other_' + field) != args.get(field)): return

		pr_doc = frappe.get_cached_doc('Pricing Rule', pricing_rules[0].name)

		if pricing_rules[0].mixed_conditions and doc:
			stock_qty, amount, items = get_qty_and_rate_for_mixed_conditions(doc, pr_doc, args)
			for pricing_rule_args in pricing_rules:
				pricing_rule_args.apply_rule_on_other_items = items

		elif pricing_rules[0].is_cumulative:
			items = [args.get(frappe.scrub(pr_doc.get('apply_on')))]
			data = get_qty_amount_data_for_cumulative(pr_doc, args, items)

			if data:
				stock_qty += data[0]
				amount += data[1]

		if pricing_rules[0].apply_rule_on_other and not pricing_rules[0].mixed_conditions and doc:
			if args.get('stock_qty') != 123456789 and doc.get('doctype') not in ['POS Invoice', 'Easy POS Invoice']:
				pricing_rules = get_qty_and_rate_for_other_item(doc, pr_doc, pricing_rules) or []
		else:
			pricing_rules = filter_pricing_rules_for_qty_amount(stock_qty, amount, pricing_rules, args)

		if not pricing_rules:
			for d in original_pricing_rule:
				if not d.threshold_percentage: continue

				msg = validate_quantity_and_amount_for_suggestion(d, stock_qty,
					amount, args.get('item_code'), args.get('transaction_type'))

				if msg:
					return {'suggestion': msg, 'item_code': args.get('item_code')}

		# add variant_of property in pricing rule
		for p in pricing_rules:
			if p.item_code and args.variant_of:
				p.variant_of = args.variant_of
			else:
				p.variant_of = None

	# find pricing rule with highest priority
	if pricing_rules:
		max_priority = max(cint(p.priority) for p in pricing_rules)
		if max_priority:
			pricing_rules = list(filter(lambda x: cint(x.priority)==max_priority, pricing_rules))

	if pricing_rules and not isinstance(pricing_rules, list):
		pricing_rules = list(pricing_rules)

	if len(pricing_rules) > 1:
		rate_or_discount = list(set(d.rate_or_discount for d in pricing_rules))
		if len(rate_or_discount) == 1 and rate_or_discount[0] == "Discount Percentage":
			pricing_rules = list(filter(lambda x: x.for_price_list==args.price_list, pricing_rules)) \
				or pricing_rules

	if len(pricing_rules) > 1 and not args.for_shopping_cart:
		frappe.throw(_("Multiple Price Rules exists with same criteria, please resolve conflict by assigning priority. Price Rules: {0}")
			.format("\n".join(d.name for d in pricing_rules)), MultiplePricingRuleConflict)
	elif pricing_rules:
		return pricing_rules[0]

def validate_quantity_and_amount_for_suggestion(args, qty, amount, item_code, transaction_type):
	fieldname, msg = '', ''
	type_of_transaction = 'purchase' if transaction_type == 'buying' else 'sale'

	for field, value in {'min_qty': qty, 'min_amt': amount}.items():
		if (args.get(field) and value < args.get(field)
			and (args.get(field) - cint(args.get(field) * args.threshold_percentage * 0.01)) <= value):
			fieldname = field

	for field, value in {'max_qty': qty, 'max_amt': amount}.items():
		if (args.get(field) and value > args.get(field)
			and (args.get(field) + cint(args.get(field) * args.threshold_percentage * 0.01)) >= value):
			fieldname = field

	if fieldname:
		msg = (_("If you {0} {1} quantities of the item {2}, the scheme {3} will be applied on the item.")
			.format(type_of_transaction, args.get(fieldname), bold(item_code), bold(args.rule_description)))

		if fieldname in ['min_amt', 'max_amt']:
			msg = (_("If you {0} {1} worth item {2}, the scheme {3} will be applied on the item.")
				.format(type_of_transaction, fmt_money(args.get(fieldname), currency=args.get("currency")),
					bold(item_code), bold(args.rule_description)))

		frappe.msgprint(msg)

	return msg

def filter_pricing_rules_for_qty_amount(qty, rate, pricing_rules, args=None):
	rules = []
	if qty == 123456789:
		return pricing_rules

	for rule in pricing_rules:
		status = False
		conversion_factor = 1

		if rule.get("uom"):
			conversion_factor = get_conversion_factor(rule.item_code, rule.uom).get("conversion_factor", 1)

		if (flt(qty) >= (flt(rule.min_qty) * conversion_factor)
			and (flt(qty)<= (rule.max_qty * conversion_factor) if rule.max_qty else True)):
			status = True

		# if user has created item price against the transaction UOM
		if args and rule.get("uom") == args.get("uom"):
			conversion_factor = 1.0

		if status and (flt(rate) >= (flt(rule.min_amt) * conversion_factor)
			and (flt(rate)<= (rule.max_amt * conversion_factor) if rule.max_amt else True)):
			status = True
		else:
			status = False

		if rule.get("uom") and args and rule.get("uom") != args.get("uom"):
			status = False

		if status:
			rules.append(rule)

	return rules

def if_all_rules_same(pricing_rules, fields):
	all_rules_same = True
	val = [pricing_rules[0].get(k) for k in fields]
	for p in pricing_rules[1:]:
		if val != [p.get(k) for k in fields]:
			all_rules_same = False
			break

	return all_rules_same

def apply_internal_priority(pricing_rules, field_set, args):
	filtered_rules = []
	for field in field_set:
		if args.get(field):
			# filter function always returns a filter object even if empty
			# list conversion is necessary to check for an empty result
			filtered_rules = list(filter(lambda x: x.get(field)==args.get(field), pricing_rules))
			if filtered_rules: break

	return filtered_rules or pricing_rules

def get_qty_and_rate_for_mixed_conditions(doc, pr_doc, args):
	sum_qty, sum_amt = [0, 0]
	items = get_pricing_rule_items(pr_doc) or []
	apply_on = frappe.scrub(pr_doc.get('apply_on'))

	if items and doc.get("items"):
		for row in doc.get('items'):
			if (row.get(apply_on) or args.get(apply_on)) not in items: continue

			if pr_doc.mixed_conditions:
				amt = flt(args.get('qty')) * flt(args.get("price_list_rate") or args.get("rate"))
				if args.get("item_code") != row.get("item_code"):
					amt = flt(row.get('qty')) * flt(row.get("price_list_rate") or args.get("rate"))

				sum_qty += flt(row.get("stock_qty")) or flt(args.get("stock_qty")) or flt(args.get("qty"))
				sum_amt += amt

		if pr_doc.is_cumulative:
			data = get_qty_amount_data_for_cumulative(pr_doc, doc, items)

			if data and data[0]:
				sum_qty += data[0]
				sum_amt += data[1]

	return sum_qty, sum_amt, items

def get_qty_and_rate_for_other_item(doc, pr_doc, pricing_rules):
	items = get_pricing_rule_items(pr_doc)

	for row in doc.items:
		if row.get(frappe.scrub(pr_doc.apply_rule_on_other)) in items:
			pricing_rules = filter_pricing_rules_for_qty_amount(row.get("stock_qty"),
				row.get("amount"), pricing_rules, row)

			if pricing_rules and pricing_rules[0]:
				pricing_rules[0].apply_rule_on_other_items = items
				return pricing_rules

def get_qty_amount_data_for_cumulative(pr_doc, doc, items=None):
	if items is None:
		items = []
	sum_qty, sum_amt = [0, 0]
	doctype = doc.get('parenttype') or doc.doctype

	date_field = 'transaction_date' if frappe.get_meta(doctype).has_field('transaction_date') else 'posting_date'

	child_doctype = '{0} Item'.format(doctype)
	apply_on = frappe.scrub(pr_doc.get('apply_on'))

	values = [pr_doc.valid_from, pr_doc.valid_upto]
	condition = ""

	if pr_doc.warehouse:
		warehouses = get_child_warehouses(pr_doc.warehouse)

		condition += """ and `tab{child_doc}`.warehouse in ({warehouses})
			""".format(child_doc=child_doctype, warehouses = ','.join(['%s'] * len(warehouses)))

		values.extend(warehouses)

	if items:
		condition = " and `tab{child_doc}`.{apply_on} in ({items})".format(child_doc = child_doctype,
			apply_on = apply_on, items = ','.join(['%s'] * len(items)))

		values.extend(items)

	data_set = frappe.db.sql(""" SELECT `tab{child_doc}`.stock_qty,
			`tab{child_doc}`.amount
		FROM `tab{child_doc}`, `tab{parent_doc}`
		WHERE
			`tab{child_doc}`.parent = `tab{parent_doc}`.name and `tab{parent_doc}`.{date_field}
			between %s and %s and `tab{parent_doc}`.docstatus = 1
			{condition} group by `tab{child_doc}`.name
	""".format(parent_doc = doctype,
		child_doc = child_doctype,
		condition = condition,
		date_field = date_field
	), tuple(values), as_dict=1)

	for data in data_set:
		sum_qty += data.get('stock_qty')
		sum_amt += data.get('amount')

	return [sum_qty, sum_amt]

def apply_pricing_rule_on_transaction(doc):
	conditions = "apply_on = 'Transaction'"

	values = {}
	conditions = get_other_conditions(conditions, values, doc)

	pricing_rules = frappe.db.sql(""" Select `tabPricing Rule`.* from `tabPricing Rule`
		where  {conditions} and `tabPricing Rule`.disable = 0
	""".format(conditions = conditions), values, as_dict=1)

	pricing_rules = filter_pricing_rules_for_time(pricing_rules, doc)

	if pricing_rules:
		pricing_rules = filter_pricing_rules_for_qty_amount(doc.total_qty,
			doc.total, pricing_rules)

		if not pricing_rules:
			remove_free_item(doc)

		for d in pricing_rules:
			if d.price_or_product_discount == 'Price':
				if d.apply_discount_on:
					doc.set('apply_discount_on', d.apply_discount_on)

				for field in ['additional_discount_percentage', 'discount_amount']:
					pr_field = ('discount_percentage'
						if field == 'additional_discount_percentage' else field)

					if not d.get(pr_field): continue

					if d.validate_applied_rule and doc.get(field) is not None and doc.get(field) < d.get(pr_field):
						frappe.msgprint(_("User has not applied rule on the invoice {0}")
							.format(doc.name))
					else:
						if not d.coupon_code_based:
							doc.set(field, d.get(pr_field))
						elif doc.get('coupon_code'):
							# coupon code based pricing rule
							coupon_code_pricing_rule = frappe.db.get_value('Coupon Code', doc.get('coupon_code'), 'pricing_rule')
							if coupon_code_pricing_rule == d.name:
								# if selected coupon code is linked with pricing rule
								doc.set(field, d.get(pr_field))
							else:
								# reset discount if not linked
								doc.set(field, 0)
						else:
							# if coupon code based but no coupon code selected
							doc.set(field, 0)

				doc.calculate_taxes_and_totals()
			elif d.price_or_product_discount == 'Product':
				item_details = frappe._dict({'parenttype': doc.doctype, 'free_item_data': []})
				get_product_discount_rule(d, item_details, doc=doc)
				apply_pricing_rule_for_free_items(doc, item_details.free_item_data)
				doc.set_missing_values()
				doc.calculate_taxes_and_totals()

def remove_free_item(doc):
	for d in doc.items:
		if d.is_free_item:
			doc.remove(d)

def get_applied_pricing_rules(pricing_rules):
	if pricing_rules:
		if pricing_rules.startswith('['):
			return json.loads(pricing_rules)
		else:
			return pricing_rules.split(',')

	return []

def get_product_discount_rule(pricing_rule, item_details, args=None, doc=None):
	free_item = pricing_rule.free_item
	if pricing_rule.same_item and pricing_rule.get("apply_on") != 'Transaction':
		free_item = item_details.item_code or args.item_code

	if not free_item:
		frappe.throw(_("Free item not set in the pricing rule {0}")
			.format(get_link_to_form("Pricing Rule", pricing_rule.name)))

	qty = pricing_rule.free_qty or 1
	if pricing_rule.is_recursive:
		transaction_qty = args.get('qty') if args else doc.total_qty
		if transaction_qty:
			qty = flt(transaction_qty) * qty

	free_item_data_args = {
		'item_code': free_item,
		'qty': qty,
		'pricing_rules': pricing_rule.name,
		'rate': pricing_rule.free_item_rate or 0,
		'price_list_rate': pricing_rule.free_item_rate or 0,
		'is_free_item': 1
	}

	item_data = frappe.get_cached_value('Item', free_item, ['item_name',
		'description', 'stock_uom'], as_dict=1)

	free_item_data_args.update(item_data)
	free_item_data_args['uom'] = pricing_rule.free_item_uom or item_data.stock_uom
	free_item_data_args['conversion_factor'] = get_conversion_factor(free_item,
		free_item_data_args['uom']).get("conversion_factor", 1)

	if item_details.get("parenttype") == 'Purchase Order':
		free_item_data_args['schedule_date'] = doc.schedule_date if doc else today()

	if item_details.get("parenttype") == 'Sales Order':
		free_item_data_args['delivery_date'] = doc.delivery_date if doc else today()

	item_details.free_item_data.append(free_item_data_args)

def apply_pricing_rule_for_free_items(doc, pricing_rule_args, set_missing_values=False):
	if pricing_rule_args:
		items = tuple((d.item_code, d.pricing_rules) for d in doc.items if d.is_free_item)

		for args in pricing_rule_args:
			if not items or (args.get('item_code'), args.get('pricing_rules')) not in items:
				doc.append('items', args)

def get_pricing_rule_items(pr_doc):
	apply_on_data = []
	apply_on = frappe.scrub(pr_doc.get('apply_on'))

	pricing_rule_apply_on = apply_on_table.get(pr_doc.get('apply_on'))

	for d in pr_doc.get(pricing_rule_apply_on):
		if apply_on == 'item_group':
			apply_on_data.extend(get_child_item_groups(d.get(apply_on)))
		else:
			apply_on_data.append(d.get(apply_on))

	if pr_doc.apply_rule_on_other:
		apply_on = frappe.scrub(pr_doc.apply_rule_on_other)
		apply_on_data.append(pr_doc.get("other_" + apply_on))

	return list(set(apply_on_data))

def validate_coupon_code(coupon_name):
	coupon = frappe.get_doc("Coupon Code", coupon_name)

	if coupon.valid_from:
		if coupon.valid_from > getdate(today()):
			frappe.throw(_("Sorry, this coupon code's validity has not started"))
	elif coupon.valid_upto:
		if coupon.valid_upto < getdate(today()):
			frappe.throw(_("Sorry, this coupon code's validity has expired"))
	elif coupon.used >= coupon.maximum_use:
		frappe.throw(_("Sorry, this coupon code is no longer valid"))

def update_coupon_code_count(coupon_name,transaction_type):
	coupon=frappe.get_doc("Coupon Code",coupon_name)
	if coupon:
		if transaction_type=='used':
			if coupon.used<coupon.maximum_use:
				coupon.used=coupon.used+1
				coupon.save(ignore_permissions=True)
			else:
				frappe.throw(_("{0} Coupon used are {1}. Allowed quantity is exhausted").format(coupon.coupon_code,coupon.used))
		elif transaction_type=='cancelled':
			if coupon.used>0:
				coupon.used=coupon.used-1
				coupon.save(ignore_permissions=True)

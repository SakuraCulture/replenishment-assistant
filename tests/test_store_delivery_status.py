"""Local status must not turn missing or unreadable data into a usable mapping."""
from contextlib import closing
from tempfile import TemporaryDirectory
import unittest

from configuration_data import delivery_status, store_context
from jst_auto_order_template import CONTACT, MAX_CELL
import jst_delivery_profiles
import payment_shop_names
import work_repository as wr


class DeliveryStatusTests(unittest.TestCase):
    def setUp(self):
        self.values = dict.fromkeys(CONTACT, '演示')
        self.values['phone'] = '00123456789'

    def status(self, **changes):
        return delivery_status({'version': 'v1', 'values': {**self.values, **changes}})

    def test_all_template_fields_are_required(self):
        self.assertEqual(self.status(), '已完善')
        self.assertIn('待补齐', delivery_status(None))
        for key, (_, title) in CONTACT.items():
            with self.subTest(field=key):
                self.assertEqual(self.status(**{key: '  '}), f'待补齐（缺{title}）')
        self.assertIn('手机、地址', self.status(phone='', address=None))
        self.assertIn('缺3 项', self.status(buyer='', city='', phone=''))

    def test_invalid_is_not_unconfigured(self):
        for phone in ('123', '0123456789A', '０１２３４５６７８９０', 12345678901):
            self.assertIn('待核', self.status(phone=phone))
        self.assertIn('待核', self.status(address='a' * (MAX_CELL+1)))
        self.assertIn('待核', delivery_status({'values':self.values}))
        self.assertIn('待核', delivery_status({'version':'v1', 'values':[]}))

    def test_shop_and_profile_errors_are_scoped_and_read_only(self):
        with TemporaryDirectory() as tmp:
            repo = wr.Repository(tmp)
            with closing(repo.connect()) as db:
                db.commit()
            code = 'QA001'
            names = payment_shop_names.load(repo.path, {code:'演示店'})
            payment_shop_names.save(repo.path, payment_shop_names.prepare(names, [
                {'store':code, 'warehouse':wh, 'value':'同名店'} for wh in payment_shop_names.WAREHOUSES]))
            for wh in payment_shop_names.WAREHOUSES:
                jst_delivery_profiles.save_profile(repo.path, code, wh, self.values, None)
            with closing(repo.connect()) as db, db:
                db.execute("UPDATE lifecycle_mappings SET payload='{}' WHERE name=?",
                           (payment_shop_names.key(code, '山东仓'),))
                db.execute("UPDATE jst_auto_profiles SET payload='{' WHERE warehouse='河北仓'")
            before = repo.path.read_bytes()
            context = store_context(repo.path, code)
            self.assertEqual(set(context['shop_errors']), {'山东仓'})
            self.assertEqual(context['names']['河北仓'], '同名店')
            self.assertEqual(delivery_status(context['shipping']['山东仓']), '已完善')
            self.assertIn('待核', delivery_status(context['shipping']['河北仓']))
            self.assertEqual(before, repo.path.read_bytes())

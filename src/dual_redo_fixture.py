"""No-network acceptance transport, available only for isolated synthetic orders."""
import os
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4
from aoxiang_client import ComponentError
from aoxiang_directory import atomic_json
from order_redo_platform_fixture import Ax, load


class ControlledAx(Ax):
    def __init__(self, root, data, component, phase):
        if (data.get('case')!='daily-dual-redo' or data.get('synthetic') is not True
                or data.get('live_platform') is not False or not (root/'laboratory/ready').is_file()
                or Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()!=root/'settings'):
            raise ValueError('仅限隔离双平台测试')
        super().__init__(root, data, component, phase)

    def request(self, action, **values):
        if action in ('session.release','configuration','setup.check_login','template.start','template.status'):
            return super().request(action,**values)
        assert self.running
        key=values.get('purchase_id')
        self.calls.append([action,key])
        file=self.root/'laboratory'/(uuid4().hex+'.req')
        atomic_json(file,{'action':action,'args':values,'phase':self.phase})
        response=file.with_suffix('.req.out')
        end=monotonic()+16
        while not response.is_file():
            if monotonic()>end:
                raise TimeoutError('隔离适配器超时 '+action)
            sleep(.03)
        answer=load(response)
        if 'error' in answer:
            exc=answer['error']
            raise ComponentError(exc['code'],exc['message'])
        return answer['value']

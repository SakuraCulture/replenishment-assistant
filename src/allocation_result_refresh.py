"""Drive the allocation view from committed results, not periodic page reloads."""
from PySide6.QtCore import QObject, QTimer, Qt
from PySide6.QtWidgets import QApplication


class AllocationRefresh(QObject):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.accepted = None
        self.serial = 0
        self.in_flight = False
        self.pending = False
        self.warning = None
        self.manual_label = None
        self.timer = QTimer(self)
        self.timer.setInterval(15000)
        self.timer.timeout.connect(self.poll)
        self.coalesce = QTimer(self)
        self.coalesce.setSingleShot(True)
        self.coalesce.setInterval(160)
        self.coalesce.timeout.connect(self.flush)
        signal = getattr(getattr(page.host, 'production_tasks', None), 'allocation_committed', None)
        if signal is not None:
            signal.connect(self.committed)
        QApplication.instance().applicationStateChanged.connect(self.activated)

    def activated(self, state):
        if state == Qt.ApplicationState.ApplicationActive and self.page.isVisible():
            self.schedule()

    def visible(self, shown):
        if shown and not self.page.closing:
            self.timer.start()
            self.schedule()
        else:
            self.timer.stop()
            self.coalesce.stop()

    def committed(self, event, owner):
        page = self.page
        if page.closing:
            return
        if owner is page and event.get('positive') and 'oid' in event:
            key = event['oid'], event['warehouse']
            if key in page.chosen:
                page.own_generations[key] = event['gid']
        self.schedule()

    def schedule(self):
        # While hidden or busy, keep at most one outstanding update. A burst of
        # warehouse commits should neither cancel a read nor starve the table.
        if self.page.closing or self.page.data is None and not self.page.reading:
            return
        self.pending = True
        self.resume()

    def manual(self):
        """Coalesce repeated clicks with one requested read. Silent polls stay silent."""
        p=self.page
        if p.closing or self.manual_label is not None:
            return
        self.manual_label=p.refresh_btn.text()
        p.refresh_btn.setText('刷新中')
        p.refresh_btn.repaint()
        self.schedule()

    def finish_manual(self):
        if self.manual_label is not None:
            self.page.refresh_btn.setText(self.manual_label)
            self.manual_label=None

    def available(self):
        p = self.page
        return (p.isVisible() and p.data is not None and not p.closing
                and not getattr(p.host, 'closing', False) and not p.worker and not p.reviewing
                and not p.reading and not self.in_flight)

    def resume(self):
        if self.pending and self.available() and not self.coalesce.isActive():
            self.coalesce.start()

    def flush(self):
        if self.pending:
            self.poll()

    def poll(self):
        if self.available():
            self.request(silent=True)

    def cancel(self):
        self.serial += 1
        self.finish_manual()
        self.page.reader.cancel()
        self.in_flight = False
        self.page.reading = False

    def request(self, *, silent=False):
        p = self.page
        self.coalesce.stop()
        self.pending = False
        self.in_flight = silent
        self.serial += 1
        serial = self.serial
        request = p.result_query()
        request['_if_current'] = self.accepted if silent else None

        def done(data):
            if serial != self.serial:
                return
            self.in_flight = False
            if p.closing:
                return
            if silent and not self.available():
                self.schedule()
                return
            if not self.pending:
                self.finish_manual()
            if self.warning and p.status.text() == self.warning[1]:
                p.status.setText(self.warning[0])
            self.warning = None
            if data is not None:
                self.accepted = p.reader.generation
                if not silent or data != p.data:
                    p.ready(data, passive=silent)
            self.resume()

        def failed(message):
            if serial != self.serial:
                return
            self.in_flight = False
            self.accepted = None
            if p.closing:
                return
            if not self.pending:
                self.finish_manual()
            if not silent:
                p.failed_read(message)
            elif self.available():
                before = p.status.text()
                if self.warning and before == self.warning[1]:
                    before = self.warning[0]
                warning = '自动更新未完成，保留上次结果。可点「刷新」重试。' + str(message)[:100]
                self.warning = (before, warning)
                p.status.setText(warning)
            self.resume()

        if silent:
            p.reader.request(request, done, failed)
        else:
            p.reader.request(request, done, failed, p.read_progress)

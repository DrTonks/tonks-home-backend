# coding: utf-8

from sleepy_app.config import PROJECT_ROOT
import json
import os
import sleepy_app.common.responses as u
from jsonc_parser.parser import JsoncParser as jsonp
import tempfile
import threading


def initJson(filename="data.json"):
    try:
        jsonData = jsonp.parse_file(str(PROJECT_ROOT / 'example.jsonc'), encoding='utf-8')
        # 原子写入
        fd, tmp_path = tempfile.mkstemp(prefix='data_', suffix='.json', dir=os.path.dirname(os.path.abspath(filename)))
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            json.dump(jsonData, file, indent=4, ensure_ascii=False)
        os.replace(tmp_path, filename)
    except:
        u.error('Create data.json failed')
        raise


class data:
    def __init__(self, filename="data.json"):
        # Share one lock with read-modify-write transactions. A reader must
        # not overwrite self.data from an old file handle during a promotion.
        self.lock = threading.RLock()
        self.filename = os.path.abspath(filename)
        os.makedirs(os.path.dirname(self.filename), exist_ok=True)
        if not os.path.exists(self.filename):
            u.warning('data.json not exist, creating')
            initJson(self.filename)
        with open(self.filename, 'r', encoding='utf-8') as file:
            self.data = json.load(file)

    def load(self):
        with self.lock, open(self.filename, 'r', encoding='utf-8') as file:
            self.data = json.load(file)

    def save(self, snapshot=None):
        with self.lock:
            if snapshot is None:
                snapshot = self.data
            # 原子写入到临时文件然后替换，避免写入中断造成损坏
            fd, tmp_path = tempfile.mkstemp(prefix='data_', suffix='.json', dir=os.path.dirname(self.filename))
            with os.fdopen(fd, 'w', encoding='utf-8') as file:
                json.dump(snapshot, file, indent=4, ensure_ascii=False)
            os.replace(tmp_path, self.filename)
            self.data = snapshot

    def dset(self, name, value):
        with self.lock:
            snapshot = self.data.copy()
            snapshot[name] = value
            self.save(snapshot)

    def dget(self, name):
        with self.lock:
            self.load()
            return self.data.get(name)

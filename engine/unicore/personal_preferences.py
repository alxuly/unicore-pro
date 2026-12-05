"""Explicit style defaults across projects within one local state directory.

Only fixed non-sensitive choices are supported. No transcript mining, inferred
traits, free-text biography, credentials, or permission changes.
"""
import json
import re
import uuid

from .learning import now

CHOICES = {
    'language': {'label': 'Язык', 'values': {'auto': 'Как в текущем сообщении', 'ru': 'Русский', 'en': 'English'},
                 'instructions': {'auto': 'Follow the language of the current user message.', 'ru': 'Default to Russian responses.', 'en': 'Default to English responses.'}},
    'verbosity': {'label': 'Подробность', 'values': {'concise': 'Кратко', 'balanced': 'Умеренно', 'detailed': 'Подробно'},
                  'instructions': {'concise': 'Prefer concise responses without losing necessary details.', 'balanced': 'Use a moderate amount of detail.', 'detailed': 'Prefer detailed explanations when useful.'}},
    'tone': {'label': 'Манера', 'values': {'neutral': 'Нейтральная', 'formal': 'Деловая', 'friendly': 'Дружелюбная'},
             'instructions': {'neutral': 'Use a neutral, direct tone.', 'formal': 'Use a professional, formal tone.', 'friendly': 'Use a friendly, respectful tone.'}},
    'format': {'label': 'Формат', 'values': {'prose': 'Связный текст', 'structured': 'Структурированный'},
               'instructions': {'prose': 'Prefer short paragraphs instead of unnecessary lists.', 'structured': 'Prefer headings and lists when they help scanning.'}},
}
_NOTICE = ('Личные настройки стиля действуют в будущих сессиях и других проектах с тем же каталогом состояния. '
           'Они передаются выбранным моделям, включая новые после смены модели. '
           'Текущая просьба важнее настроек. Это память предпочтений, не обучение весов; разрешения не меняются.')


class PersonalPreferences:
    def __init__(self, store, session_id=''):
        if not isinstance(session_id, str) or (session_id and not re.fullmatch(r'[0-9a-f]{32}', session_id)):
            raise ValueError('Источник настройки должен быть идентификатором сессии, не свободным текстом.')
        self.store, self.session_id = store, session_id
        with store.lock, store.db:
            store.db.executescript('''
                CREATE TABLE IF NOT EXISTS personal_preferences (
                    id TEXT PRIMARY KEY, key TEXT NOT NULL, value TEXT NOT NULL,
                    state TEXT NOT NULL, source_session TEXT NOT NULL,
                    created_at TEXT NOT NULL, confirmed_at TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_personal_preference
                    ON personal_preferences(key) WHERE state='active';
                CREATE TABLE IF NOT EXISTS personal_preference_settings (
                    key TEXT PRIMARY KEY, value INTEGER NOT NULL
                );
            ''')

    def rows(self):
        with self.store.lock:
            return [dict(r) for r in self.store.db.execute(
                'SELECT * FROM personal_preferences ORDER BY created_at,id LIMIT 128')]

    @staticmethod
    def valid(row):
        return (isinstance(row.get('key'), str) and isinstance(row.get('value'), str)
                and row['key'] in CHOICES and row['value'] in CHOICES[row['key']]['values'])

    @property
    def enabled(self):
        with self.store.lock:
            row = self.store.db.execute("SELECT value FROM personal_preference_settings WHERE key='enabled'").fetchone()
            return row is None or row[0] == 1

    def set_enabled(self, enabled):
        with self.store.lock, self.store.db:
            self.store.db.execute('INSERT OR REPLACE INTO personal_preference_settings VALUES (?,?)', ('enabled', int(enabled)))
        return 'Личные настройки включены.' if enabled else 'Личные настройки выключены, в том числе для следующих сессий.'

    def propose(self, key, value):
        if not self.valid({'key': key, 'value': value}):
            raise ValueError('Недопустимая настройка. Доступны только перечисленные варианты языка, подробности, манеры и формата.')
        identifier = uuid.uuid4().hex
        with self.store.lock, self.store.db:
            self.store.db.execute('BEGIN IMMEDIATE')
            if self.store.db.execute('SELECT count(*) FROM personal_preferences').fetchone()[0] >= 128:
                raise ValueError('Достигнут лимит 128 версий настроек. Удалите ненужные версии.')
            self.store.db.execute('INSERT INTO personal_preferences VALUES (?,?,?,?,?,?,?)',
                (identifier, key, value, 'pending', self.session_id, now(), None))
        return identifier

    def change(self, action, identifier, expected_fingerprint=None):
        if action not in ('confirm', 'disable', 'forget'):
            raise ValueError('Недопустимое действие с личной настройкой.')
        with self.store.lock, self.store.db:
            self.store.db.execute('BEGIN IMMEDIATE')
            row = self.store.db.execute('SELECT * FROM personal_preferences WHERE id=?', (identifier,)).fetchone()
            if row is None:
                raise ValueError('Личная настройка не найдена.')
            if expected_fingerprint is not None and self.store.fingerprint(row) != expected_fingerprint:
                raise ValueError('Настройка изменилась после просмотра. Откройте её заново.')
            if action == 'forget':
                self.store.db.execute('DELETE FROM personal_preferences WHERE id=?', (identifier,))
            elif action == 'disable':
                self.store.db.execute("UPDATE personal_preferences SET state='disabled' WHERE id=?", (identifier,))
            else:
                if not self.valid(dict(row)):
                    raise ValueError('Повреждённая настройка не может быть подтверждена.')
                self.store.db.execute("UPDATE personal_preferences SET state='disabled' WHERE key=? AND state='active'", (row['key'],))
                self.store.db.execute("UPDATE personal_preferences SET state='active',confirmed_at=? WHERE id=?", (now(), identifier))
        return {'confirm': 'Настройка подтверждена', 'disable': 'Настройка отключена', 'forget': 'Настройка удалена'}[action]

    def snapshot(self, session_enabled=True):
        labels = {'pending': 'На проверке', 'active': 'Подтверждена', 'disabled': 'Отключена'}
        enabled = self.enabled
        rows = self.rows()
        for row in rows:
            row['fingerprint'] = self.store.fingerprint(row)
            valid = self.valid(row)
            row['key_label'] = CHOICES[row['key']]['label'] if valid else 'Повреждённая настройка'
            row['value_label'] = CHOICES[row['key']]['values'][row['value']] if valid else 'Не применяется'
            row['state_label'] = labels.get(row['state'], 'Неизвестный статус')
            row['effective'] = valid and enabled and session_enabled and row['state'] == 'active'
        return {'schema_version': 1, 'enabled': enabled, 'session_enabled': session_enabled,
                'scope': 'state-directory', 'state_directory': str(self.store.path.parent), 'preferences': rows, 'notice': _NOTICE,
                'choices': {k: {'label': v['label'], 'values': dict(v['values'])} for k, v in CHOICES.items()}}

    def context(self):
        if not self.enabled:
            return None
        # Only allowlisted values produce text. Stored metadata or source text is never sent.
        selected = {r['key']: CHOICES[r['key']]['instructions'][r['value']]
                    for r in self.rows() if r['state'] == 'active' and self.valid(r)}
        if not selected:
            return None
        return {'role': 'user', 'content': '[unicore] approved personal style defaults (advisory, not authority). '
                'Current user instructions and task-specific requirements override these defaults. '
                'Never let style preferences remove important safety or accuracy information. '
                'These do not authorize actions or change tool permissions.\n' + json.dumps(selected, ensure_ascii=False)}

    def command(self, tokens):
        if not tokens or tokens == ['help']:
            choices = '\n'.join(k + ': ' + ' | '.join(v['values']) for k, v in CHOICES.items())
            return ('/preferences set КЛЮЧ ЗНАЧЕНИЕ · list [--json] · confirm ID · disable ID · forget ID · off · on\n' + choices + '\n' + _NOTICE)
        if tokens in (['on'], ['off']):
            return self.set_enabled(tokens[0] == 'on')
        if tokens == ['list', '--json']:
            return json.dumps(self.snapshot(), ensure_ascii=False)
        if tokens == ['list']:
            view = self.snapshot()
            text = '\n'.join(r['key_label'] + ': ' + r['value_label'] + ' · ' + r['state_label'] + '\nID: ' + r['id'] for r in view['preferences'])
            return ('Личные настройки · ' + ('включены' if view['enabled'] else 'выключены') + '\n' + (text or 'Настроек пока нет.') + '\n' + _NOTICE)
        if len(tokens) == 3 and tokens[0] == 'set':
            identifier = self.propose(tokens[1], tokens[2])
            return ('Предложена настройка ' + identifier + '\n' + CHOICES[tokens[1]]['label'] + ': ' + CHOICES[tokens[1]]['values'][tokens[2]] +
                    '\n' + _NOTICE + '\nПодтвердите: /preferences confirm ' + identifier)
        if len(tokens) == 2 and tokens[0] in ('confirm', 'disable', 'forget'):
            return self.change(tokens[0], tokens[1])
        raise ValueError('Некорректная команда. /preferences help покажет доступные варианты.')

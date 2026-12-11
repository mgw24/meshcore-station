import os

DB_URL = os.getenv('DATABASE_URL', 'sqlite:////tmp/meshcore-station-test.sqlite')
RADIO_DEVICE = os.getenv('RADIO_DEVICE_IN_CONTAINER', '/dev/meshcore')
USERNAME = os.getenv('ADMIN_USERNAME', 'admin')
HASH_SALT = os.getenv('ADMIN_PASSWORD_SALT', '')
PASSWORD_HASH = os.getenv('ADMIN_PASSWORD_HASH', '')
SESSION_SECRET = os.getenv('SESSION_SECRET', '')
COOKIE_SECURE = os.getenv('COOKIE_SECURE', 'false').lower() == 'true'

RADIO_POWER_SOURCE = os.getenv('RADIO_POWER_SOURCE', 'usb').strip().lower()

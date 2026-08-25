import storage
from datetime import datetime, timedelta
storage.init_db()
old = (datetime.utcnow() - timedelta(days=6)).isoformat(timespec='seconds')
for p in storage.get_prospects():
    storage.update_prospect(p['id'], last_contacted=old)
print('Backdated')

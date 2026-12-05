from datetime import datetime, timedelta, timezone

import pytest

from grocery.magnit_photo_cache import MagnitPhotoCache


CLOCK = datetime(2026,12,5,tzinfo=timezone.utc)
URL = ('https://images-foodtech.magnit.ru/' + 'A'*43
       + '/rs:fit:1600:1600/plain/s3://img-dostavka/catalog/pim/goods/1003/image/'
       + 'b'*32 + '.jpeg@webp')
RESIZED = URL.replace('rs:fit:1600:1600','rs:fit:400:400')
DIFFERENT_SIGNATURE = URL.replace('A'*43,'C'*43)


def result(url=URL, *, checked=CLOCK, **updates):
    return {'state':'working','url':url,'mime':'image/webp','sha256':'a'*64,
            'checked_at':checked.isoformat(),**updates}


def test_cache_returns_original_public_proof_for_exact_url():
    cache = MagnitPhotoCache()
    photo = result(stock=11,nutrition={'protein':15},store_id='431066')
    assert cache.remember(URL,photo,as_of=CLOCK)
    photo['sha256'] = 'b'*64
    reused = cache.lookup(URL,as_of=CLOCK+timedelta(seconds=30))
    assert reused == result()
    reused['checked_at'] = 'changed'
    assert cache.lookup(URL,as_of=CLOCK) == result()
    assert cache.lookup(RESIZED,as_of=CLOCK) is None
    assert cache.lookup(DIFFERENT_SIGNATURE,as_of=CLOCK) is None
    assert MagnitPhotoCache().lookup(URL,as_of=CLOCK) is None


@pytest.mark.parametrize(('url','photo'),[
    (URL,result(state='not_found')),
    (URL,result(state='unverified')),
    (URL,result(state='invalid_image')),
    (URL,result(mime='text/html')),
    (URL,result(sha256='bad')),
    (URL,result(checked_at='invalid')),
    (RESIZED,result()),
    ('https://example.test/other.webp',result('https://example.test/other.webp')),
])
def test_cache_declines_failed_or_mismatched_results(url,photo):
    cache = MagnitPhotoCache()
    assert not cache.remember(url,photo,as_of=CLOCK)
    assert cache.lookup(url,as_of=CLOCK) is None


def test_cached_expires_using_original_age_and_monotonic_time(monkeypatch):
    monotonic_time = 100
    monkeypatch.setattr('grocery.magnit_photo_cache.monotonic',lambda:monotonic_time)
    cache = MagnitPhotoCache(ttl_seconds=60)
    proof = result(checked=CLOCK-timedelta(seconds=45))
    assert cache.remember(URL,proof,as_of=CLOCK)
    monotonic_time += 14
    assert cache.lookup(URL,as_of=CLOCK)==proof
    monotonic_time += 2
    assert cache.lookup(URL,as_of=CLOCK) is None
    assert not cache.remember(URL,proof,as_of=CLOCK+timedelta(seconds=16))
    assert not cache.remember(URL,result(checked=CLOCK+timedelta(seconds=1)),as_of=CLOCK)


def test_cache_rejects_proof_before_recovery_or_after_wall_clock_expiry():
    cache = MagnitPhotoCache()
    assert cache.remember(URL,result(),as_of=CLOCK)
    clock = CLOCK+timedelta(seconds=10)
    same_instant = CLOCK.astimezone(timezone(timedelta(hours=3))).isoformat()
    assert cache.lookup(URL,not_before=same_instant,as_of=clock)==result()
    assert cache.lookup(URL,not_before=clock.isoformat(),as_of=clock) is None
    assert cache.lookup(URL,not_before='unverified',as_of=clock) is None
    assert cache.lookup(URL,as_of=CLOCK+timedelta(seconds=301)) is None


def test_lru_capacity_discard_and_older_proofs():
    cache = MagnitPhotoCache(max_entries=2)
    assert cache.remember(URL,result(),as_of=CLOCK)
    assert cache.remember(RESIZED,result(RESIZED),as_of=CLOCK)
    assert cache.lookup(URL,as_of=CLOCK)==result()
    assert cache.remember(DIFFERENT_SIGNATURE,result(DIFFERENT_SIGNATURE),as_of=CLOCK)
    assert cache.lookup(RESIZED,as_of=CLOCK) is None
    assert not cache.remember(URL,result(checked=CLOCK-timedelta(seconds=1),sha256='b'*64),as_of=CLOCK)
    assert cache.lookup(URL,as_of=CLOCK)==result()
    cache.discard(URL)
    assert cache.lookup(URL,as_of=CLOCK) is None
    assert cache.lookup(DIFFERENT_SIGNATURE,as_of=CLOCK)==result(DIFFERENT_SIGNATURE)

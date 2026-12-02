"""Exercise the local API routes on a clean, offline checkout."""
import asyncio

import httpx

from grocery.server import app


async def check():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
        for path in ('/health', '/api/zones', '/api/coverage', '/api/catalog-progress', '/', '/wishlist'):
            response = (await client.get(path)).raise_for_status()
            print(response.status_code, path)
        state = (await client.get('/api/wishlist')).raise_for_status().json()
        assert state['counts']['wishlist'] == 0, 'Use an isolated checkout with an empty runtime.'


if __name__ == '__main__':
    asyncio.run(check())

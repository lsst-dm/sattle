# This file is part of sattle.
#
# Developed for the LSST Data Management System.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

from collections import defaultdict
import asyncio
from aiohttp import web
from time import time, monotonic
import logging
import os
import resource
import requests
import logging.config
from astropy.time import Time, TimeDelta
import datetime
from lsst.sattle import sattle, sattlePy
from lsst.sattle.pullCatalog import SatCatFetcher

# Constants for logging and self testing
from .constants import (
    LOGGING, SELFTEST_LINE1, SELFTEST_LINE2, SELFTEST_JD_START, SELFTEST_JD_END,
    visit_id_ctx, detector_id_ctx,
)

# When ALL_CATS is True, read_tles fetches both catalogs
ALL_CATS = os.environ.get("SATTLE_ALL_CATS", "true").lower() != "false"
CATALOG_REFRESH_INTERVAL = 3600   # 1 hour between refresh attempts
CATALOG_REFRESH_TIMEOUT = 600     # 10 minutes max per refresh attempt
CATALOG_AGE_WARNING_HOURS = 24
CATALOG_AGE_ERROR_HOURS = 72      # 3 days
MAX_CACHE_VISITS = 1000
MAX_HISTORICAL_CATALOGS = 10
HISTORICAL_RETRY_DELAY = 60
logger = logging.getLogger(__name__)


def _catalog_age_hours(tle_catalog_timestamp):
    """Return the age of the TLE catalog in hours, or None if no timestamp."""
    if tle_catalog_timestamp is None:
        return None
    catalog_time = datetime.datetime.fromisoformat(tle_catalog_timestamp)
    now = datetime.datetime.now(datetime.timezone.utc)
    return (now - catalog_time).total_seconds() / 3600


def _default_refresh_status():
    return {
        'last_refresh_success': None,
        'last_refresh_error': None,
        'last_refresh_timestamp': None,
        'refresh_success_count': 0,
        'refresh_failure_count': 0,
    }


def _evict_oldest_visits(cache, max_size):
    """Evict the oldest cache entries when the cache exceeds max_size."""
    if len(cache) < max_size:
        return 0
    entries = sorted(
        cache.items(),
        key=lambda item: item[1].get('compute_time', 0),
    )
    evict_count = len(cache) - max_size + 1
    for visit_id, _ in entries[:evict_count]:
        cache.pop(visit_id, None)
    logger.warning(f"Cache eviction: removed {evict_count} oldest entries, "
                   f"{len(cache)} remaining (limit {max_size})")
    return evict_count


def _startup_self_test():
    """Verify the C++ sattle module can parse TLEs and compute positions."""
    tle = sattle.TleType()
    sattle.parse_elements(SELFTEST_LINE1, SELFTEST_LINE2, tle)

    inputs = sattle.Inputs()
    inputs.target_ra = 38.0
    inputs.target_dec = 7.0
    inputs.search_radius = 180.0
    inputs.ht_in_meters = 2662.75
    inputs.jd = [SELFTEST_JD_START, SELFTEST_JD_END]

    out = sattle.calc_sat(inputs, tle)
    if not (any(out.ra) and any(out.dec)):
        raise RuntimeError("Startup self-test failed: calc_sat returned zero coordinates. "
                           "Check that the current sattle module is passing testes"
                           "locally before restarting apptainer.")
    logger.info("Startup self-test passed")


def tle_time_to_jd(tle_time_str):
    """Convert TLE time format (YYDDD.DDDDDDDD) to Julian Date

    Inputs
    ------
        tle_time_str: `str`
    """
    year = int(tle_time_str[:2])
    days = float(tle_time_str[2:])

    if year < 57:
        year += 2000
    else:
        year += 1900

    base_date = datetime.datetime(year, 1, 1)
    time_delta = datetime.timedelta(
        days=(days - 1))
    date_time = base_date + time_delta

    return Time(date_time, scale='utc').jd


def format_date_for_catalog(mjd):
    """Convert MJD to the required catalog query format

    Inputs
    ------
        mjd: `float`
            Modified Julian Date in float format

    Returns
    -------
        date_string: `str`
            Formatted date string in the form
            %3E2024-11-22T22:40:30%2C%3C2024-11-23T3:20:30
    """

    t = Time(mjd, format='mjd')

    # Create a window around the observation time
    window = TimeDelta(0.3833, format='jd')
    start_time = t - window
    end_time = t + window

    start_str = start_time.datetime.strftime('%Y-%m-%dT%H:%M:%S')
    end_str = end_time.datetime.strftime('%Y-%m-%dT%H:%M:%S')
    date_string = f"%3E{start_str}%2C%3C{end_str}"
    observation_date = t.datetime.strftime('%Y-%m-%dT%H:%M:%S')

    return date_string, observation_date


def get_current_tle_time():
    """Get the current TLE time in YYDDD.DDDDDDDD format."""
    now = datetime.datetime.now(datetime.timezone.utc)
    # Get year in YY format
    year = now.year % 100

    # Get day of year (1-366) and fractional part of the day
    day_of_year = now.timetuple().tm_yday

    # Calculate fractional part of day
    fractional_day = (now.hour * 3600 + now.minute * 60 + now.second) / 86400.0

    # Format as YYDDD.DDDDDDDD
    # Multiply year by 1000 to shift it left
    # Add the day and fractional part
    tle_time = (year * 1000) + float(day_of_year) + fractional_day

    return tle_time


def merge_and_deduplicate_catalogs(omm, omm_cui, date=None):
    """Merge and deduplicate OMM and OMM_CUI catalogs based on satellite number
     and time difference.

    Parameters
    ----------
    omm: `list`
        List of dictionaries containing TLE data from main catalog
    omm_cui: `list`
        List of dictionaries containing TLE data from CUI catalog
    date: `float`, optional
        Target date in MJD format for comparing TLE epochs

    Returns
    -------
    list
        Combined and deduplicated list of TLE entries
    """
    # Create a dictionary to store the best TLE for each satellite
    satellite_tles = {}

    # Process both catalogs
    for entry in omm + omm_cui:
        if 'TLE_LINE1' not in entry or 'TLE_LINE2' not in entry:
            continue

        line1 = entry['TLE_LINE1']
        line2 = entry['TLE_LINE2']
        sat_num = line1[2:7]  # Satellite number from TLE

        if date:
            # Calculate time difference if date is provided
            epoch_time = Time(tle_time_to_jd(line1[18:32]), format='jd',
                              scale='utc')
            time_diff = abs((float(date) - epoch_time.mjd) * 24.0)
        else:
            # For current catalog, use current time
            time_diff = abs(
                get_current_tle_time() - float(line1[18:32])) * 24.0

        # Update dictionary if this is a new satellite or has a smaller time
        # difference
        if sat_num not in satellite_tles or time_diff < \
                satellite_tles[sat_num]['time_diff']:
            satellite_tles[sat_num] = {
                'line1': line1.strip(),
                'line2': line2.strip(),
                'time_diff': time_diff
            }

    # Convert back to list format
    tle_entries = [(data['line1'], data['line2'])
                   for data in satellite_tles.values()]

    return tle_entries


def read_tles(tle_source, filename=None, write_file=False, params=None, date=None, all_cats=True):
    """Read TLEs from a source.
         Parameters
        ----------
        tle_soure: `str`
            String identifying what source will be used to retrieve the tles.
        filename: `str`
            If tle_source is 'tle_file', this is the path to the file.
        write_file: `bool`
            A list of tles which will be added to the satellite cache.
        Returns
        -------
        tles: `list`
            List of TLE objects.

    """
    tles = []
    tle_age = []

    if tle_source == 'satchecker_query':
        logger.info("TLE source: satchecker")
        start_time = params['start_time_jd']

        base_url = "https://dev.satchecker.cps.iau.noirlab.edu"
        test_url = f"{base_url}/fov/satellite-passes/"

        response = requests.get(test_url, params=params, timeout=70)
        if response.status_code == 200:
            satellite_json = response.json()['data']['satellites']

            for sat_name in satellite_json.keys():
                norad_id = satellite_json[sat_name]['norad_id']

                params = {
                    "id": norad_id,
                    "id_type": 'catalog',
                    "start_date_jd": start_time - 0.6,
                    "end_date_jd": start_time + 0.6, }

                base_url = "https://dev.satchecker.cps.iau.noirlab.edu"
                test_url = f"{base_url}/tools/get-tle-data/"

                response = requests.get(test_url, params=params, timeout=70)

                # Here we need to only select the most recent tle
                if response.json():

                    first = True
                    for entry in response.json():
                        epoch = Time(entry['epoch'][:-4], scale='utc')
                        current_epoch_delta = abs(epoch.jd - start_time)
                        logger.info(f"Epoch delta: {current_epoch_delta}")
                        logger.info(f"Date: {date}")

                        # Only the lowest time delta will get added to the list
                        # for a specific satellite
                        if first:
                            tle = TLE(entry['tle_line1'], entry['tle_line2'])
                            epoch_delta = current_epoch_delta
                            first = False
                        elif epoch_delta > current_epoch_delta:
                            epoch_delta = current_epoch_delta
                            tle = TLE(entry['tle_line1'], entry['tle_line2'])
                    tles.append(tle)
                else:
                    logger.info("No valid TLE.")
        else:
            logger.error(f"Failed to fetch TLE data: status {response.status_code}")

    if tle_source == 'tle_file':
        logger.info("TLE source: file")
        with open(filename, 'r') as file:
            # Read the contents of the file
            tles_raw = file.read()

            lines = tles_raw.splitlines()
            i = 0
            while i < len(lines):
                line1 = lines[i].strip()
                line2 = lines[i + 1].strip()
                if line1.startswith('1 ') and line2.startswith('2 '):
                    tle = TLE(line1, line2)
                    tles.append(tle)
                    i += 2  # Move to the next pair of lines
                else:
                    i += 1  # Skip to the next line if not a valid pair

    elif tle_source == 'catalog':
        logger.info("TLE source: catalog")
        # If a date is provided, use that date, otherwise use the current date
        # This allows us to use historical catalogs
        scf = SatCatFetcher(eltype="gp")
        if date:
            formated_date, observation_formated_date = format_date_for_catalog(date)
            omm, _ = scf.fetch_catalogs(source='gp_history', epoch=formated_date)
            logger.info(f"Historical catalog: date={date}, satellites={len(omm)}")
        else:
            # Defaults to pulling the current catalog
            omm, _ = scf.fetch_catalogs()
            logger.info(f"Current catalog satellites: {len(omm)}")

        if all_cats:
            if date:
                logger.info(f"Fetching historical CUI catalog date: {date}")
                scf = SatCatFetcher(eltype='satf', use_folder=True)
                omm_cui, _ = scf.fetch_catalogs(observation_epoch=observation_formated_date)
            else:
                logger.info("Fetching CUI catalog")
                scf = SatCatFetcher(eltype='satf', use_folder=True)
                omm_cui, _ = scf.fetch_catalogs()
            logger.info(f"Number of satellites in CUI catalog: {len(omm_cui)}")
            if not omm_cui:
                raise ValueError("No data returned from CUI satellite catalog.")

            # Merge and deduplicate the catalogs
            tle_entries = merge_and_deduplicate_catalogs(omm, omm_cui, date)
            logger.info(f"After deduplication the number of unique satellite is: {len(tle_entries)}")
        else:
            tle_entries = [(entry['TLE_LINE1'], entry['TLE_LINE2'])
                           for entry in omm
                           if 'TLE_LINE1' in entry and 'TLE_LINE2' in entry]

        if date:
            satellite_tles = {}
            long_delta = 0
            short_delta = 0
            total_delta = 0.0
            long_delta_val = 0.0
            short_delta_val = 0.0

            for line1, line2 in tle_entries:
                # Get satellite number from TLE (columns 3-7 in line 1)
                sat_num = line1[2:7]
                epoch_time = Time(tle_time_to_jd(line1[18:32]), format='jd', scale='utc')
                time_diff = abs((float(date) - epoch_time.mjd) * 24.0)

                # If this satellite hasn't been seen before or if this TLE is
                # closer to the target date
                if sat_num not in satellite_tles or time_diff < \
                        satellite_tles[sat_num]['time_diff']:
                    satellite_tles[sat_num] = {
                        'line1': line1.strip(),
                        'line2': line2.strip(),
                        'time_diff': time_diff
                    }

            # Process only the closest TLEs
            for sat_data in satellite_tles.values():
                tle = TLE(sat_data['line1'], sat_data['line2'])
                tles.append(tle)
                time_delta = sat_data['time_diff']
                logger.debug(f"Epoch difference: {time_delta:.2f}h")
                total_delta += time_delta
                if time_delta > 12.0:
                    long_delta += 1
                    long_delta_val += time_delta
                else:
                    short_delta += 1
                    short_delta_val += time_delta

                tle_age.append(sat_data['time_diff'])
        else:
            # Current catalog
            long_delta = 0
            short_delta = 0
            total_delta = 0.0
            long_delta_val = 0.0
            short_delta_val = 0.0

            for line1, line2 in tle_entries:
                tle = TLE(line1.strip(), line2.strip())
                tles.append(tle)
                time_delta = abs((get_current_tle_time() - float(
                    line1[18:32]))) * 24.0
                total_delta += time_delta
                tle_age.append(time_delta)
                if time_delta > 12.0:
                    long_delta += 1
                    long_delta_val += time_delta
                else:
                    short_delta += 1
                    short_delta_val += time_delta

        logger.info("The total number of satellites is " + str(len(tles)))
        logger.info("The number of satellites with long time deltas is " + str(long_delta))
        logger.info("The number of satellites with short time deltas is " + str(short_delta))
        if len(tles) > 0:
            logger.info("The average time delta of the satellite tles is " + str(total_delta / len(tles)))
        if long_delta > 0:
            logger.info("The average long time delta is " + str(long_delta_val / long_delta))
        if short_delta > 0:
            logger.info("The average short time delta is " + str(short_delta_val / short_delta))

        if not tles:
            raise ValueError(
                "No valid TLEs after catalog fetch and "
                "deduplication. Check catalog sources.")

    else:
        raise ValueError(f"Invalid tle_source: {tle_source}. Please "
                         f"provide TLE source (catalog, sat_code, tle_file)")

    # TODO: remove in final product, used for testing only
    if write_file:
        with open('tle_output.txt', 'w') as file:
            for tle in tles:
                file.write(f"{tle.line1}\n")
                file.write(f"{tle.line2}\n")

    return tles, tle_age


class TLE:
    def __init__(self, line1, line2):
        self.line1 = line1.strip()
        self.line2 = line2.strip()

    def __repr__(self):
        return f"TLE(line1='{self.line1}', line2='{self.line2}')"


async def cache_update(visit_satellite_cache, tles, force_update=None):
    """Main loop that clears the cache according to the clock."""
    interval = 10  # seconds
    expire_cache_time_min = 10080  # minutes (7 days)

    while True:
        try:
            await asyncio.sleep(interval)

            time_now = time()

            expired = [
                visit_id
                for visit_id, cache in visit_satellite_cache.items()
                if time_now > (cache['compute_time'] + expire_cache_time_min * 60)
            ]
            for visit_id in expired:
                visit_satellite_cache.pop(visit_id, None)

            _evict_oldest_visits(visit_satellite_cache, MAX_CACHE_VISITS)

        except Exception as e:
            # So you can observe on disconnects and such.
            logger.exception(e)
            raise

    return


async def tle_update(app):
    """Refresh the TLE catalog on a fixed interval."""
    while True:
        status = app['tle_refresh_status']
        try:
            # With no catalog, retry after 1, 2, 4, ... minutes, up to an hour.
            delay = CATALOG_REFRESH_INTERVAL
            if app.get('tle_catalog_timestamp') is None:
                delay = min(60 * 2**status['refresh_failure_count'], delay)
            await asyncio.sleep(delay)
            if app['tle_refresh_lock'].locked():
                logger.info("Skipping hourly TLE refresh, a refresh is already in progress")
                continue
            async with app['tle_refresh_lock']:
                new_tles, new_tles_age = await asyncio.wait_for(
                    asyncio.to_thread(read_tles, 'catalog', all_cats=ALL_CATS),
                    timeout=CATALOG_REFRESH_TIMEOUT,
                )
                app['tles'] = new_tles
                app['tles_age'] = new_tles_age
                app['tle_catalog_timestamp'] = (
                    datetime.datetime.now(datetime.timezone.utc).isoformat()
                )
                status['last_refresh_success'] = True
                status['last_refresh_error'] = None
                status['last_refresh_timestamp'] = app['tle_catalog_timestamp']
                status['refresh_success_count'] += 1
                logger.info(f"Hourly TLE refresh succeeded: {len(new_tles)} satellites")

        except asyncio.TimeoutError:
            msg = (f"TLE catalog refresh timed out after "
                   f"{CATALOG_REFRESH_TIMEOUT}s, keeping current catalog")
            logger.warning(msg)
            status['last_refresh_success'] = False
            status['last_refresh_error'] = msg
            status['last_refresh_timestamp'] = (
                datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            status['refresh_failure_count'] += 1

        except Exception as e:
            logger.exception("TLE catalog refresh failed")
            status['last_refresh_success'] = False
            status['last_refresh_error'] = str(e)
            status['last_refresh_timestamp'] = (
                datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            status['refresh_failure_count'] += 1


async def aio_scheduler_status_handler(request):
    """Status monitor"""
    # http://HOST:PORT/?interval=90
    interval = int(request.GET.get('interval', 1))

    # Without the Content-Type, most (all?) browsers will not render
    # partially downloaded content. Note, the response type is
    # StreamResponse not Response.
    resp = web.StreamResponse(status=200,
                              reason='OK',
                              headers={'Content-Type': 'text/html'})

    # The StreamResponse is a FSM. Enter it with a call to prepare.
    await resp.prepare(request)

    while True:
        try:
            resp.write(' {} {} |'.format(
                request.app['myobj'].letters,
                request.app['myobj'].numbers).encode('utf-8'))

            # Yield to the scheduler so other processes do stuff.
            await resp.drain()

            # This also yields to the scheduler, but your server
            # probably won't do something like this.
            await asyncio.sleep(interval)
        except Exception as e:
            # So you can observe on disconnects and such.
            logger.exception(e)
            raise

    return resp


async def get_cache_handler(request):
    """Precompute satellite cache given visit information"""
    logger.info(f"Cache request ({request.content_length} bytes)")
    cache = request.app['visit_satellite_cache']

    return web.json_response(cache)


async def health_handler(request):
    """Health check -- verifies C++ layer and reports operational state."""
    try:
        _startup_self_test()
    except Exception as e:
        return web.json_response(
            {"status": "unhealthy", "error": str(e)}, status=500)

    cache = request.app.get('visit_satellite_cache', {})
    age = _catalog_age_hours(request.app.get('tle_catalog_timestamp'))

    if age is None or age > CATALOG_AGE_ERROR_HOURS:
        health_status = "critical"
        http_status = 503
    elif age > CATALOG_AGE_WARNING_HOURS:
        health_status = "degraded"
        http_status = 200
    else:
        health_status = "healthy"
        http_status = 200

    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return web.json_response({
        "status": health_status,
        "cached_visits": len(cache),
        "cache_max_visits": MAX_CACHE_VISITS,
        "memory_peak_rss_mb": round(rss_kb / 1024, 1),
        "tle_catalog_timestamp": request.app.get('tle_catalog_timestamp'),
        "tle_catalog_age_hours": round(age, 1) if age is not None else None,
        "tle_refresh_status": request.app.get('tle_refresh_status'),
    }, status=http_status)


async def refresh_tles_handler(request):
    """Refresh the TLE catalog on demand."""
    lock = request.app['tle_refresh_lock']
    if lock.locked():
        return web.json_response(
            {"status": "in_progress", "error": "A TLE refresh is already running"},
            status=409)

    status = request.app['tle_refresh_status']
    async with lock:
        try:
            tles, tles_age = await asyncio.wait_for(
                asyncio.to_thread(read_tles, 'catalog', all_cats=ALL_CATS),
                timeout=CATALOG_REFRESH_TIMEOUT,
            )
            request.app['tles'] = tles
            request.app['tles_age'] = tles_age
            request.app['tle_catalog_timestamp'] = (
                datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            status['last_refresh_success'] = True
            status['last_refresh_error'] = None
            status['last_refresh_timestamp'] = request.app['tle_catalog_timestamp']
            status['refresh_success_count'] += 1
            logger.info(f"TLE catalog refreshed: {len(tles)} satellites")
            return web.json_response({
                "status": "refreshed",
                "satellite_count": len(tles),
            })
        except asyncio.TimeoutError:
            msg = f"TLE refresh timed out after {CATALOG_REFRESH_TIMEOUT}s"
            logger.error(msg)
            status['last_refresh_success'] = False
            status['last_refresh_error'] = msg
            status['last_refresh_timestamp'] = (
                datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            status['refresh_failure_count'] += 1
            return web.json_response(
                {"status": "timeout", "error": msg}, status=504)
        except Exception as e:
            logger.exception("TLE refresh failed")
            status['last_refresh_success'] = False
            status['last_refresh_error'] = str(e)
            status['last_refresh_timestamp'] = (
                datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            status['refresh_failure_count'] += 1
            return web.json_response(
                {"status": "failed", "error": str(e)}, status=500)


async def visit_handler(request):
    """Precompute satellite cache given visit information"""
    data = await request.json()
    visit_id_ctx.set(str(data.get('visit_id', '-')))
    logger.info(f"Visit request ({request.content_length} bytes): {data}")

    expected_columns = ['visit_id', 'exposure_start_mjd', 'exposure_end_mjd',
                        'boresight_ra', 'boresight_dec']

    cache = request.app['visit_satellite_cache']
    sattleTask = request.app['sattleTask']

    for col in expected_columns:
        if col not in data:
            msg = f"Missing column {col}."
            return web.Response(status=400, text=msg)

    is_historical = data.get('historical', False)
    cache_key = f"{data['visit_id']}_historical" if is_historical else data['visit_id']

    # Check catalog freshness once for all non-historical visits, before
    # cache logic.  Historical visits fetch their own date-specific catalog
    # so they skip this check.
    catalog_warning = None
    if not is_historical:
        age = _catalog_age_hours(request.app.get('tle_catalog_timestamp'))
        if age is None or age > CATALOG_AGE_ERROR_HOURS:
            age_str = f"{age:.1f}h" if age is not None else "unknown"
            msg = (f"TLE catalog is stale ({age_str}). "
                   f"Limit: {CATALOG_AGE_ERROR_HOURS}h. Refresh the catalog.")
            logger.error(msg)
            return web.Response(status=503, text=msg)
        if age > CATALOG_AGE_WARNING_HOURS:
            catalog_warning = f'199 sattle "TLE catalog is {age:.1f}h old"'
            logger.warning(f"TLE catalog is {age:.1f}h old")

    if cache_key in cache:
        if is_historical:
            msg = f"Visit {data['visit_id']} already loaded."
            return web.Response(status=200, text=msg)

        # Check cache catalog timestamp vs the current catalog timestamp.
        # Catalog freshness is already verified above, so we only need to
        # compare timestamps to decide whether to recompute.
        cached_ts = cache[cache_key].get('tle_catalog_timestamp')
        current_ts = request.app.get('tle_catalog_timestamp')

        # Recompute only if the app has a catalog newer than the cached one
        newer_catalog = (cached_ts is None or current_ts > cached_ts)
        # If there is not a newer catalog, no need to recompute for current
        # visits
        if not newer_catalog:
            msg = f"Visit {data['visit_id']} already loaded."
            return web.Response(status=200, text=msg)
        logger.info(f"Recomputing visit {data['visit_id']}: "
                    f"cached catalog={cached_ts}, current catalog={current_ts}")

    try:
        # Used if re-running a pipeline on previous visits.
        # A global lock serializes all historical requests so that
        # batch-mode visits arriving in parallel don't each fire
        # their own catalog fetch to space-track.org.  The first
        # request through fetches the catalog and writes to the
        # cache; subsequent requests for the same visit find the
        # cache populated and return immediately.
        if is_historical:
            date_key = str(round(data['exposure_start_mjd'], 1))
            async with request.app['historical_catalog_lock']:
                # Re-check the cache inside the lock: another request
                # may have populated it while processing
                if cache_key in cache:
                    msg = f"Visit {data['visit_id']} already loaded."
                    return web.Response(status=200, text=msg)
                catalogs = request.app['historical_catalogs']
                if date_key not in catalogs:
                    backoff = request.app['historical_backoff']
                    wait = backoff['retry_at'] - monotonic()
                    if wait > 0:
                        msg = f"Last historical catalog fetch failed, retry in {wait:.0f}s"
                        return web.Response(status=503, text=msg,
                                            headers={'Retry-After': str(int(wait) + 1)})
                    try:
                        catalog = await asyncio.wait_for(
                            asyncio.to_thread(
                                read_tles, 'catalog', date=date_key, all_cats=ALL_CATS),
                            timeout=CATALOG_REFRESH_TIMEOUT,
                        )
                    except Exception:
                        backoff['retry_at'] = monotonic() + HISTORICAL_RETRY_DELAY
                        raise
                    if len(catalogs) >= MAX_HISTORICAL_CATALOGS:
                        catalogs.pop(next(iter(catalogs)))
                    catalogs[date_key] = catalog
                tles, tles_age = catalogs[date_key]
                logger.info(f"Using historical catalog: date={data['exposure_start_mjd']}")

                matched_satellites = sattleTask.run(
                    visit_id=data['visit_id'],
                    exposure_start_mjd=data['exposure_start_mjd'],
                    exposure_end_mjd=data['exposure_end_mjd'],
                    boresight_ra=data['boresight_ra'],
                    boresight_dec=data['boresight_dec'],
                    tles=tles,
                    tles_age=tles_age)

                # Write to cache inside the lock so it is visible to
                # other requests as soon as they acquire it.
                _evict_oldest_visits(cache, MAX_CACHE_VISITS)
                cache[cache_key]['matched_satellites'] = matched_satellites
                cache[cache_key]['compute_time'] = time()
                cache[cache_key]['tle_catalog_timestamp'] = request.app.get('tle_catalog_timestamp')
        else:
            tles = request.app['tles']
            tles_age = request.app['tles_age']

            if not tles:
                msg = ("No TLE catalog loaded. "
                       "Refresh the catalog and retry.")
                logger.error(msg)
                return web.Response(status=503, text=msg)

            matched_satellites = sattleTask.run(
                visit_id=data['visit_id'],
                exposure_start_mjd=data['exposure_start_mjd'],
                exposure_end_mjd=data['exposure_end_mjd'],
                boresight_ra=data['boresight_ra'],
                boresight_dec=data['boresight_dec'],
                tles=tles,
                tles_age=tles_age)

            _evict_oldest_visits(cache, MAX_CACHE_VISITS)
            cache[cache_key]['matched_satellites'] = matched_satellites
            cache[cache_key]['compute_time'] = time()
            cache[cache_key]['tle_catalog_timestamp'] = request.app.get('tle_catalog_timestamp')

    except asyncio.TimeoutError:
        msg = (f"Historical catalog fetch timed out after "
               f"{CATALOG_REFRESH_TIMEOUT}s")
        logger.error(msg)
        return web.Response(status=504, text=msg)
    except Exception as e:
        # So you can observe on disconnects and such.
        logger.exception(e)
        msg = f"Failed to compute: {e}"
        return web.Response(status=500, text=msg)
    msg = f"Succesfully cached satellites for visit {cache_key}"
    logger.info(msg)
    response = web.Response(status=200, text=msg)
    if catalog_warning:
        response.headers['Warning'] = catalog_warning
    return response


async def diasource_handler(request):
    """Return allow_list for provided diasources"""
    data = await request.json()
    visit_id_ctx.set(str(data.get('visit_id', '-')))
    detector_id_ctx.set(str(data.get('detector_id', '-')))
    logger.debug(f"Diasource request ({request.content_length} bytes): {data}")

    expected_columns = ['visit_id', 'detector_id', 'diasources']

    for col in expected_columns:
        if col not in data:
            msg = f"Missing column {col}."
            return web.Response(status=400, text=msg)
    logger.info(f"Diasource filter request for visit: {data['visit_id']}, detector: {data['detector_id']}")

    visit_id = data['visit_id']
    detector_id = data['detector_id']
    is_historical = data.get('historical', False)
    # Create the same cache key format as used in visit_handler
    cache_key = f"{data['visit_id']}_historical" if is_historical else data['visit_id']

    cache = request.app['visit_satellite_cache']

    if cache_key not in cache:
        # If not present, pipelines will request a re-try to load the visit
        # into the cache one time.
        msg = f"Visit {cache_key} not in cache"
        logger.info(msg)
        return web.Response(status=404, text=msg)

    catalog_warning = None
    if not is_historical:
        cached_ts = cache[cache_key].get('tle_catalog_timestamp')
        age = _catalog_age_hours(cached_ts)
        if age is None or age > CATALOG_AGE_ERROR_HOURS:
            age_str = f"{age:.1f}h" if age is not None else "unknown"
            msg = (f"TLE catalog is stale ({age_str}). "
                   f"Limit: {CATALOG_AGE_ERROR_HOURS}h. Refresh the catalog.")
            logger.error(msg)
            return web.Response(status=503, text=msg)
        if age > CATALOG_AGE_WARNING_HOURS:
            catalog_warning = f'199 sattle "TLE catalog is {age:.1f}h old"'
            logger.warning(f"TLE catalog is {age:.1f}h old")

    try:
        logger.info(f"Running satellite filter for visit: {data['visit_id']}, "
                    f"detector: {data['detector_id']}")
        sattleFilterTask = sattlePy.SattleFilterTask()
        allow_list = sattleFilterTask.run(cache[cache_key], data['diasources'], visit_id, detector_id)

    except Exception as e:
        # So you can observe on disconnects and such.
        logger.exception(e)
        msg = f"Failed computing allow_list for visit {cache_key}, detector {detector_id}"
        logger.info(msg)
        return web.Response(status=400, text=msg)

    data = {'visit_id': visit_id,
            'detector_id': detector_id,
            'allow_list': allow_list}

    logger.info(f"Returning allow_list for visit: {data['visit_id']},  detector: {data['detector_id']}")

    response = web.json_response(data)
    if catalog_warning:
        response.headers['Warning'] = catalog_warning
    return response


async def start_background_tasks(app):
    """Start background tasks when the app starts."""
    app['cache_update_task'] = asyncio.create_task(
        cache_update(app['visit_satellite_cache'], app['tles']))
    app['tle_update_task'] = asyncio.create_task(tle_update(app))


async def cleanup_background_tasks(app):
    """Cancel background tasks on shutdown."""
    for key in ('cache_update_task', 'tle_update_task'):
        task = app.get(key)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def create_app(visit_satellite_cache, tles, tles_age,
               sattleTask, tle_catalog_timestamp):
    """Build and return the aiohttp Application."""
    app = web.Application(client_max_size=40 * 1024 * 1024)
    app.router.add_route('GET', "/health", health_handler)
    app.router.add_route('PUT', "/visit_cache", visit_handler)
    app.router.add_route('GET', "/visit_cache", get_cache_handler)
    app.router.add_route('PUT', "/diasource_allow_list", diasource_handler)
    app.router.add_route('POST', "/refresh_tles", refresh_tles_handler)

    app['visit_satellite_cache'] = visit_satellite_cache
    app['tles'] = tles
    app['tles_age'] = tles_age
    app['sattleTask'] = sattleTask
    app['tle_catalog_timestamp'] = tle_catalog_timestamp
    app['tle_refresh_status'] = _default_refresh_status()
    app['tle_refresh_lock'] = asyncio.Lock()
    app['historical_catalog_lock'] = asyncio.Lock()
    app['historical_catalogs'] = {}
    app['historical_backoff'] = {'retry_at': 0}

    app.on_startup.append(start_background_tasks)
    app.on_cleanup.append(cleanup_background_tasks)

    return app


def main():
    logging.config.dictConfig(LOGGING)

    _startup_self_test()

    visit_satellite_cache = defaultdict(dict)
    # Current catalog will always be loaded.
    try:
        tles, tles_age = read_tles('catalog', all_cats=ALL_CATS)
        tle_catalog_timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    except Exception:
        logger.exception("Initial TLE catalog fetch failed; "
                         "starting with empty catalog, background refresh will retry")
        tles, tles_age = [], []
        tle_catalog_timestamp = None
    sattleTask = sattlePy.SattleTask()

    app = create_app(visit_satellite_cache, tles, tles_age,
                     sattleTask, tle_catalog_timestamp)
    logger.info("Server ready!")
    web.run_app(app, host='0.0.0.0', port=9999)

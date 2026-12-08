"""

"""

import collections
import concurrent.futures
import json
import os
import re
import urllib.parse

import bs4
import numpy as np
import pandas as pd
import requests
import shapely.geometry
from pyhelpers.ops import fake_requests_headers, standardize_column_names, update_dict
from pyrcs.parser import parse_tr

from pydriosm.downloader._file_formats import GEOFABRIK_FILE_FORMATS
from pydriosm.utils import first_unique


# == Geofabrik =====================================================================================

def _parse_geofabrik_raw_directory_index_cell(td, base_url):
    """
    Classify a `<td>` by its content, not its position.

    :param td: A table-cell element from the raw-directory-index table.
    :type td: bs4.element.Tag
    :param base_url: URL of the page the cell was parsed from, used to resolve relative links.
    :type base_url: str
    :return: Mapping of one or more output column names to values.
        Returns an empty dict if the cell cannot be classified.
    :rtype: dict
    """

    a_tag = td.find('a')
    if a_tag is not None:
        href = a_tag.get('href')
        text = a_tag.get_text(strip=True)
        if not text:
            return {}
        return {
            'filename': text,
            'url': urllib.parse.urljoin(base_url, href) if href else None,
        }

    time_tag = td.find('time')
    if time_tag is not None:
        return {
            'last_modified': time_tag.get('title'),
            'last_modified_iso': time_tag.get('datetime'),
            'last_modified_relative': time_tag.get_text(strip=True),
        }

    text = td.get_text(strip=True)
    if text and re.compile(r'\s*[\d.]+\s*[KMGT]?B\s*', re.IGNORECASE).fullmatch(text):
        return {'filesize': text}

    return {}


def get_geofabrik_raw_directory_index(url):
    # noinspection PyShadowingNames,PyUnresolvedReferences
    """
    Get a raw directory index (including download information of older file logs).

    :param url: URL of a web page of a data resource (e.g. a subregion).
    :type url: str
    :return: Information of raw directory index.
    :rtype: pandas.DataFrame | None

    **Examples**::

        >>> from pydriosm.downloader.web_parser import get_geofabrik_raw_directory_index

        >>> url = 'https://download.geofabrik.de/'
        >>> raw_directory_index = get_geofabrik_raw_directory_index(url)
        Traceback (most recent call last):
            ... ...
        ValueError: No 'details' tag (e.g. <div>) found on the page.

        >>> url = 'https://download.geofabrik.de/europe/great-britain.html'
        >>> raw_directory_index = get_geofabrik_raw_directory_index(url)
        >>> type(raw_directory_index)
        pandas.DataFrame
        >>> raw_directory_index.columns.tolist()
        ['filename',
         'url',
         'last_modified',
         'last_modified_iso',
         'last_modified_relative',
         'filesize']
    """

    with requests.get(url=url, headers=fake_requests_headers()) as response:
        response.raise_for_status()  # Raise an exception for HTTP errors
        soup = bs4.BeautifulSoup(response.content, features='html.parser')

    # Extract table data
    cold_soup = soup.find('div', attrs={'id': 'details'})
    if not cold_soup:
        raise ValueError("No 'details' tag (e.g. <div>) found on the page.")

    # Extract headers and rows
    tds = []
    for tr in cold_soup.find_all('tr'):
        if tr.find_all('th'):
            # Header row: not used to build the frame (see note below)
            continue

        row = {}
        for td in tr.find_all('td'):
            cell = _parse_geofabrik_raw_directory_index_cell(td, base_url=url)
            for key in cell:
                if key in row:
                    raise ValueError(
                        f"Duplicate column '{key}' encountered while parsing a row from '{url}'."
                    )
            row.update(cell)

        if row:
            tds.append(row)

    if not tds:
        raise ValueError("No raw directory index is available on the web page.")

    # Create DataFrame
    data = pd.DataFrame(tds)
    data = standardize_column_names(data)

    # Fail loudly if the page structure has changed in a way the parser cannot handle
    column_names = [
        'filename',
        'url',
        'last_modified',
        'last_modified_iso',
        'last_modified_relative',
        'filesize',
    ]
    missing = set(column_names) - set(data.columns)
    if missing:
        raise ValueError(f"Parsed table is missing expected columns: {missing}")

    # Parse the ISO timestamp; leave the human-readable forms as strings
    data['last_modified_iso'] = pd.to_datetime(data['last_modified_iso'], utc=True, errors='coerce')

    # Reorder for a stable, predictable column order
    data = data[column_names]

    return data


def _parse_geofabrik_download_index_urls(urls):
    """
    Parse the dictionary of download URLs in the (original) dataframe of download index.

    :param urls: (original) series of the URLs provided in the official download index
    :type urls: pandas.Series
    :return: download index with parsed data of the URLs for downloading data
    :rtype: pandas.DataFrame

    .. seealso::

        - Examples for the method
          :meth:`~pydriosm.downloader.GeofabrikDownloader.get_download_index`.
    """

    if isinstance(urls, pd.Series):
        dat = urls.map(lambda x: pd.DataFrame.from_dict(data=x, orient='index').T).values
    else:
        dat = [pd.DataFrame.from_dict(data=x, orient='index').T for x in urls]

    # Concatenate all DataFrames and rename columns
    download_index_urls = pd.DataFrame(pd.concat(dat, ignore_index=True)).rename(
        columns={'pbf': '.osm.pbf', 'shp': '.shp.zip', 'bz2': '.osm.bz2'})

    # Replace NaN with None
    download_index_urls = download_index_urls.replace({np.nan: None})

    return download_index_urls


def fetch_geofabrik_download_index():
    """
    Fetch the official index of downloads for all available geographic (sub)regions.

    :return: the official index of all downloads
    :rtype: pandas.DataFrame

    **Examples**::

        >>> from pydriosm.downloader.web_parser import fetch_geofabrik_download_index

        >>> geofabrik_download_index = fetch_geofabrik_download_index()

        >>> type(geofabrik_download_index)
        pandas.DataFrame

        >>> geofabrik_download_index.shape
        (554, 18)

        >>> geofabrik_download_index.head()
                    id  ...                                            history
        0          act  ...  https://osm-internal.download.geofabrik.de/aus...
        1  afghanistan  ...  https://osm-internal.download.geofabrik.de/asi...
        2       africa  ...  https://osm-internal.download.geofabrik.de/afr...
        3      albania  ...  https://osm-internal.download.geofabrik.de/eur...
        4      alberta  ...  https://osm-internal.download.geofabrik.de/nor...

        [5 rows x 18 columns]

    .. seealso::

        - Examples for the method
          :meth:`~pydriosm.downloader.GeofabrikDownloader.get_download_index`.
    """

    url = 'https://download.geofabrik.de/index-v1.json'

    with requests.get(url=url, headers=fake_requests_headers()) as response:
        response.raise_for_status()
        raw_data = pd.DataFrame(json.loads(response.content)['features'])

    # Process 'properties'
    properties = pd.DataFrame(raw_data['properties'].to_list()).replace({np.nan: None})

    # Process 'geometry'
    geometry_ = pd.DataFrame(raw_data['geometry'].to_list())
    geometry = geometry_.apply(
        lambda x: getattr(shapely.geometry, x['type'])(
            [shapely.geometry.Polygon(x['coordinates'][0][0])]), axis=1)
    geometry = pd.DataFrame(geometry, columns=['geometry'])

    data = pd.DataFrame(pd.concat([properties, geometry], axis=1))

    # Process 'name'
    temp_names = data['name'].str.strip().str.replace('<br />', ' ')
    data['name'] = temp_names.map(
        lambda x: x.replace('us/', '').title() if x.startswith('us/') else x)

    temp = (k for k, v in collections.Counter(data['name']).items() if v > 1)
    duplicates = {i: x for k in temp for i, x in enumerate(data['name']) if x == k}
    for i in duplicates:
        if data.at[i, 'id'].startswith('us/'):
            data.at[i, 'name'] += ' (US)'

    # Process 'urls'
    urls_column_name = 'urls'
    urls = _parse_geofabrik_download_index_urls(data[urls_column_name])
    data = data.drop(columns=[urls_column_name])

    # Put all together
    download_index = pd.concat([data, urls], axis=1)

    return download_index


def _parse_geofabrik_subregion_table_tr(tr, url):
    """
    Parse a table row element from a Geofabrik subregion HTML table.

    Extracts textual content, download URLs, and metadata from ``<td>`` elements
    contained within a ``<tr>`` tag.

    :param tr: Table row tag under a ``<table>`` tag of a subregion's HTML data.
    :type tr: bs4.element.Tag
    :param url: URL of a subregion's web page.
    :type url: str
    :return: Extracted cell data including subregion names, URLs, and file sizes.
    :rtype: list

    .. seealso::

        - Examples for the method
          :meth:`~pydriosm.downloader.GeofabrikDownloader.get_subregion_table`.
    """

    td_data = []

    for td in tr.find_all('td'):
        a_tag = td.find('a', href=True)
        td_link = urllib.parse.urljoin(url, a_tag['href']) if a_tag else None

        if td.has_attr('class'):
            # noinspection PyArgumentList
            td_text = td.get_text(separator=' ', strip=True)
            td_data.extend([td_text, td_link])

        else:
            style: str = td.get('style', '')
            if 'border-left' in style:
                cleaned_text = re.sub(r'[()]', '', td.text.strip().replace('\xa0', ' '))
                td_data.append(cleaned_text)
            else:
                td_data.append(td_link)

    return td_data


def fetch_geofabrik_subregion_table(url, return_soup=False):
    # noinspection unresolved-references,shadowing-names
    """
    Fetch download information for all geographic subregions on a Geofabrik web page.

    Parses the HTML content of a Geofabrik regional page to construct a table containing
    subregion names, page links and direct download links for available OSM data formats.

    :param url: URL of a Geofabrik regional web page.
    :type url: str
    :param return_soup: Whether to also return the parsed soup. Defaults to ``False``.
    :type return_soup: bool
    :return: Subregion table (and soup if requested), or ``None`` if no table found.
    :rtype: tuple[pandas.DataFrame | None, bs4.BeautifulSoup] | pandas.DataFrame | None

    .. note::

        The schema is stable: recognised format columns (``.osm.pbf``, ``.gpkg.zip``, ``.shp.zip``)
        and ``.osm.pbf-size`` are always present, populated with ``None`` where a format is not
        offered on this page. This keeps the concatenated catalogue consistent when formats are
        temporarily absent from some pages. A ``<format>-size`` column carries the size text shown
        alongside that format's link, where present.

    **Examples**::

        >>> from pydriosm.downloader.web_parser import fetch_geofabrik_subregion_table

        >>> # Download information on the homepage
        >>> url = 'https://download.geofabrik.de/'
        >>> subregion_table = fetch_geofabrik_subregion_table(url)
        >>> subregion_table
                       subregion  ...                                          .gpkg.zip
        0                 Africa  ...                                                NaN
        1             Antarctica  ...  https://download.geofabrik.de/antarctica/antar...
        2                   Asia  ...                                                NaN
        3  Australia and Oceania  ...                                                NaN
        4        Central America  ...                                                NaN
        5                 Europe  ...                                                NaN
        6          North America  ...                                                NaN
        7          South America  ...                                                NaN

        [8 rows x 5 columns]

        >>> subregion_table.columns.to_list()
        ['subregion', 'subregion-url', '.osm.pbf', '.osm.pbf-size', '.gpkg.zip']

        >>> # Download information about 'Great Britain'
        >>> url = 'https://download.geofabrik.de/europe/united-kingdom.html'
        >>> subregion_table = fetch_geofabrik_subregion_table(url)
        >>> subregion_table
                  subregion  ...                                          .gpkg.zip
        0           Bermuda  ...  https://download.geofabrik.de/europe/united-ki...
        1           England  ...  https://download.geofabrik.de/europe/united-ki...
        2  Falkland Islands  ...  https://download.geofabrik.de/europe/united-ki...
        3          Scotland  ...  https://download.geofabrik.de/europe/united-ki...
        4             Wales  ...  https://download.geofabrik.de/europe/united-ki...

        [5 rows x 5 columns]

        >>> # Download information about 'Antarctica'
        >>> url = 'https://download.geofabrik.de/antarctica.html'
        >>> subregion_table = fetch_geofabrik_subregion_table(url)
        >>> subregion_table is None
        True
    """

    with requests.get(url, headers=fake_requests_headers()) as response:
        response.raise_for_status()
        soup = bs4.BeautifulSoup(response.content, features='html.parser')

    _region_header_re = re.compile('region', re.I)
    _ext_re = re.compile(r'(\.[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)$')

    rows = []
    for table in soup.find_all('table'):
        if not any(_region_header_re.search(th.get_text()) for th in table.find_all('th')):
            continue
        for tr in table.find_all('tr'):
            cells = tr.find_all('td')
            if len(cells) < 2:
                continue
            row = {'subregion': cells[0].get_text(strip=True), 'subregion-url': None}
            a0 = cells[0].find('a')
            if a0 and a0.get('href'):
                row['subregion-url'] = urllib.parse.urljoin(url, a0['href'])

            last_fmt = None
            for cell in cells[1:]:
                text = cell.get_text(strip=True)
                fmt_here = None
                for a in cell.find_all('a'):
                    path = urllib.parse.urlparse(a.get('href', '')).path
                    m = _ext_re.search(path)
                    if not m:
                        continue
                    fmt = m.group(1).lower()
                    if fmt in ('.html', '.htm'):
                        continue
                    fmt_here = fmt
                    row[fmt] = urllib.parse.urljoin(url, a['href'])
                    break

                target = fmt_here or last_fmt
                if target:
                    size = re.search(r'\(([^)]+)\)', text)
                    if size:
                        row[f'{target}-size'] = size.group(1).strip()

                if fmt_here:
                    last_fmt = fmt_here

            if row['subregion']:
                rows.append(row)

    if not rows:
        return (None, soup) if return_soup else None

    df = pd.DataFrame(rows)

    # Stable schema: pad known formats and '.osm.pbf-size' with None where absent.
    for fmt in GEOFABRIK_FILE_FORMATS:
        if fmt not in df.columns:
            df[fmt] = None
    if '.osm.pbf-size' not in df.columns:
        df['.osm.pbf-size'] = None

    # Order: identity, then known formats (+ their sizes when present), then extras.
    cols = ['subregion', 'subregion-url']
    for fmt in GEOFABRIK_FILE_FORMATS:
        cols.append(fmt)
        if f'{fmt}-size' in df.columns:
            cols.append(f'{fmt}-size')
    cols += [c for c in df.columns if c not in cols]

    return (df[cols], soup) if return_soup else df[cols]


def _fetch_geofabrik_subregion_table(url, subregion, verbose=False):
    # noinspection shadowing-names
    """
    Fetch the subregion table of a Geofabrik page, tolerating a 404.

    Some Geofabrik pages emit a subregion ``href`` that resolves to a non-existent
    path because the region is served as a sibling of the parent shown on the page.
    When the given ``url`` returns 404, this helper collapses the last-but-one path
    segment once (``.../<parent>/<subregion>/`` -> ``.../<subregion>/``) and retries.
    If the retry also fails, or the URL has too few path segments to collapse, the
    subregion is treated as a leaf and ``None`` is returned.

    This function is structural: it does not special-case any region name.

    :param url: URL of the Geofabrik page whose subregion table is to be fetched.
    :type url: str
    :param subregion: Name of the subregion, used only in warning messages.
    :type subregion: str
    :param verbose: Whether to print a warning when a table cannot be fetched.
        Defaults to ``False``.
    :type verbose: bool
    :return: The subregion table, or ``None`` if it cannot be fetched.
    :rtype: pandas.DataFrame | None

    **Examples**::

        >>> from pydriosm.downloader.web_parser import _fetch_geofabrik_subregion_table

        >>> url = 'https://download.geofabrik.de/europe/united-kingdom.html'
        >>> table = _fetch_geofabrik_subregion_table(url, subregion='United Kingdom')
        >>> table is not None
        True

        >>> # A URL whose path is mis-nested falls back to the collapsed path
        >>> url = 'https://download.geofabrik.de/russia/northwestern-fed-district/kaliningrad/'
        >>> table = _fetch_geofabrik_subregion_table(url, subregion='Kaliningrad')
        >>> table is None  # if the working page has no subregion table
        True
    """

    try:
        return fetch_geofabrik_subregion_table(url)
    except requests.HTTPError as e:
        if e.response is None or e.response.status_code != 404:
            raise

        parsed = urllib.parse.urlparse(url)
        segments = [s for s in parsed.path.split('/') if s]
        if len(segments) < 2:
            if verbose:
                print(f"    Warning: '{subregion}' table not found at {url} (404).")
            return None

        collapsed_path = '/' + '/'.join(segments[:-2] + [segments[-1]]) + '/'
        collapsed = urllib.parse.urlunparse(parsed._replace(path=collapsed_path))

        try:
            return fetch_geofabrik_subregion_table(collapsed)
        except requests.HTTPError:
            if verbose:
                print(f"    Warning: '{subregion}' table not found at {url} or {collapsed} (404).")
            return None


def fetch_geofabrik_continent_tables():
    # noinspection PyShadowingNames
    """
    Fetch download catalogs for all Geofabrik continent regions.

    Scans the Geofabrik homepage to identify all continental subregions and fetches the
    subregion download table for each continent.

    :return: A dictionary mapping continent names to their subregion download tables, or ``None``.
    :rtype: dict[str, pandas.DataFrame | None] | None

    **Examples**::

        >>> from pydriosm.downloader.web_parser import fetch_geofabrik_continent_tables
        >>> continent_tables = fetch_geofabrik_continent_tables()
        >>> type(continent_tables)
        dict
        >>> list(continent_tables)
        ['Africa',
         'Antarctica',
         'Asia',
         'Australia and Oceania',
         'Central America',
         'Europe',
         'North America',
         'South America']
    """

    url = 'https://download.geofabrik.de/'

    with requests.get(url=url, headers=fake_requests_headers()) as response:
        response.raise_for_status()
        soup = bs4.BeautifulSoup(markup=response.content, features='html.parser')

    # Scan the homepage to collect info of regions for each continent
    tds = soup.find_all('td', attrs={'class': 'subregion'})
    continent_names = []
    continent_links = []

    for td in tds:
        a_tag = td.find('a')
        if a_tag and a_tag.get('href'):
            continent_names.append(a_tag.get_text(strip=True))
            continent_links.append(urllib.parse.urljoin(url, a_tag.get('href')))

    continent_links_dat = [fetch_geofabrik_subregion_table(url=c_url) for c_url in continent_links]

    return dict(
        zip(continent_names, continent_links_dat)
    )


def _rectify_compiled_geofabrik_tiers(region_subregion_tier, having_no_subregions):
    try:
        # Rectify tiers
        region_subregion_tier['Asia']['China']['Taiwan'] = region_subregion_tier['Asia']['Taiwan']
        region_subregion_tier['Asia'].pop('Taiwan')

        # Replace duplicated names
        region_subregion_tier['North America']['United States of America']['Georgia (US)'] = \
            region_subregion_tier['North America']['United States of America'].pop('Georgia')
        having_no_subregions.append('Georgia (US)')

        idx = len(having_no_subregions) - 1 - having_no_subregions[::-1].index('Georgia')
        having_no_subregions[idx] = 'Georgia (US)'

        having_no_subregions = list(first_unique(having_no_subregions))

    except KeyError:
        pass

    return region_subregion_tier, having_no_subregions


def compile_geofabrik_region_subregion_tiers(subregion_tables, verbose=2, indent_level=0,
                                             is_root=True, starting_message=None,
                                             end_message="\n"):
    # noinspection PyShadowingNames
    """
    Finds all (sub)regions and their subregions.

    :param subregion_tables: download URLs of subregions;
        see examples of the methods
        :meth:`~pydriosm.downloader.GeofabrikDownloader.get_subregion_table` and
        :meth:`~pydriosm.downloader.GeofabrikDownloader.get_continent_tables`
    :type subregion_tables: dict
    :param verbose:
    :type verbose: bool | int
    :param indent_level:
    :type indent_level: str | int
    :param is_root:
    :type is_root: bool
    :param starting_message:
    :type starting_message: str | None
    :param end_message:
    :type end_message: str
    :return: a dictionary of region-subregion, and a list of (sub)regions without subregions
    :rtype: tuple[dict, list]

    **Examples**::

        >>> from pydriosm.downloader.web_parser import (
        ...     compile_geofabrik_region_subregion_tiers,
        ...     fetch_geofabrik_continent_tables,
        ... )

        >>> continent_tables = fetch_geofabrik_continent_tables()

        >>> region_subregion_tier, having_no_subregions = \
        ...     compile_geofabrik_region_subregion_tiers(continent_tables, verbose=2)

    .. seealso::

        - Examples for the method
          :meth:`~pydriosm.downloader.GeofabrikDownloader.get_region_subregion_tier`.
    """

    if verbose == 2 and is_root:
        if starting_message is None:
            print("Starting to compile Geofabrik region-subregion tier ... ")
        else:
            print(starting_message)

    region_subregion_tiers = {}

    # Identify regions that have subregions
    having_subregions = {
        region: table
        for region, table in subregion_tables.items()
        if table is not None
    }
    having_no_subregions = [
        region for region in subregion_tables
        if region not in having_subregions
    ]

    # Ensure all regions are included, even those without subregions
    for region in subregion_tables:
        if region not in region_subregion_tiers:  # Store regions with no subregions as None
            region_subregion_tiers.update({region: None})

    for region, table in having_subregions.items():
        subregions = set(table['subregion']) if not table.empty else None
        update_dict(region_subregion_tiers, {region: subregions}, inplace=True)

    # Track continent (top-level regions)
    is_top_tier = indent_level == 0

    # Process each continent separately
    for region_name, subregion_table in having_subregions.items():
        if verbose == 2:
            print("  " * (indent_level + 1) + region_name + " ... ")  # Print with indentation

        sub_subregion_tables = {
            subregion: _fetch_geofabrik_subregion_table(url, subregion, verbose=(verbose == 2))
            for subregion, url in
            zip(subregion_table['subregion'], subregion_table['subregion-url'])
        }

        sub_tiers, no_subregions = compile_geofabrik_region_subregion_tiers(
            sub_subregion_tables,
            verbose=verbose,
            indent_level=indent_level + 1,
            is_root=False
        )

        having_no_subregions.extend(no_subregions)

        region_subregion_tiers.update({region_name: sub_tiers})

        # Print message when a continent has finished processing
        if verbose == 2 and is_top_tier:
            print(
                "  " * (indent_level + 1) + f"(✔️ Finished processing subregions of {region_name})")

    region_subregion_tiers, having_no_subregions = _rectify_compiled_geofabrik_tiers(
        region_subregion_tiers, having_no_subregions)

    if verbose == 2 and is_root:
        print("✅ Successfully compiled Geofabrik region-subregion tier.", end=end_message)

    return region_subregion_tiers, having_no_subregions


def fetch_geofabrik_catalogue():
    # noinspection PyShadowingNames
    """
    Retrieves and compiles a catalogue of available OSM dataset downloads from Geofabrik.

    :return: A catalogue of available downloads.
    :rtype: pandas.DataFrame

    **Examples**::

        >>> from pydriosm.downloader.web_parser import fetch_geofabrik_catalogue

        >>> geofabrik_catalogue = fetch_geofabrik_catalogue()

        >>> type(geofabrik_catalogue)
        pandas.DataFrame
        >>> geofabrik_catalogue.shape
        (554, 5)

        >>> geofabrik_catalogue.head()
                       subregion  ...                                          .gpkg.zip
        0                 Africa  ...                                               None
        1             Antarctica  ...  https://download.geofabrik.de/antarctica/antar...
        2                   Asia  ...                                               None
        3  Australia and Oceania  ...                                               None
        4        Central America  ...                                               None

        [5 rows x 5 columns]

        >>> geofabrik_catalogue.columns.to_list()
        ['subregion', 'subregion-url', '.osm.pbf', '.osm.pbf-size', '.gpkg.zip']

    .. seealso::

        - Examples for the method
          :meth:`GeofabrikDownloader.get_catalogue()
          <pydriosm.downloader.GeofabrikDownloader.get_catalogue>`.
    """

    url = 'https://download.geofabrik.de/'

    home_table, soup = fetch_geofabrik_subregion_table(url=url, return_soup=True)

    # Fetch subregion tables concurrently
    subregion_urls = [
        urllib.parse.urljoin(url, td.a.get('href'))
        for td in soup.find_all('td', attrs={'class': 'subregion'})
    ]

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        subregion_tables = list(filter(
            lambda x: x is not None,
            executor.map(
                lambda u: _fetch_geofabrik_subregion_table(u, subregion=u),
                subregion_urls)))

    # Recursive processing of subregions
    all_tables = [home_table] + subregion_tables
    processed_urls = set(subregion_urls)

    while subregion_tables:
        new_subregion_tables = []

        next_items = [
            (u, name)
            for tbl in subregion_tables
            for u, name in zip(tbl['subregion-url'], tbl['subregion'])
            if u not in processed_urls
        ]

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            results = list(executor.map(
                lambda item: _fetch_geofabrik_subregion_table(item[0], subregion=item[1]),
                next_items))

        for (u, _), result in zip(next_items, results):
            if result is not None:
                processed_urls.add(u)
                new_subregion_tables.append(result)

        subregion_tables = new_subregion_tables
        all_tables.extend(new_subregion_tables)

    # Compile final catalogue
    catalogue = (
        pd.concat(all_tables, axis=0, ignore_index=True)
        .drop_duplicates(ignore_index=True)
    )

    # Handle duplicate subregion names
    duplicates = {
        i: x for i, x in enumerate(catalogue['subregion'])
        if catalogue['subregion'].tolist().count(x) > 1
    }

    for i in duplicates:
        url_ = catalogue.loc[i, 'subregion-url']
        if url_ and ('us/' in url_ or 'north-america' in url_):
            catalogue.loc[i, 'subregion'] += ' (US)'

    return catalogue.replace({np.nan: None})


def fetch_valid_geofabrik_subregion_names():
    """
    Fetches names of all available geographic (sub)regions.

    :return: names of all geographic (sub)regions available on Geofabrik free download server
    :rtype: set

    .. seealso::

        - Examples for the method
          :meth:`~pydriosm.downloader.GeofabrikDownloader.get_valid_subregion_names`.
    """

    download_index = fetch_geofabrik_download_index()

    valid_subregion_names = set(download_index['name'])

    return valid_subregion_names


# == BBBike ========================================================================================

def fetch_bbbike_cities(url, raise_error=True):
    # noinspection PyShadowingNames
    """
    Fetches the names of all the available cities.

    :return: list of names of cities available on BBBike free download server
    :rtype: list

    .. note::

        - This function is used internally by
          :meth:`BBBikeDownloader.get_bbbike_cities
          <pydriosm.downloader.BBBikeDownloader.get_bbbike_cities>`, which uses
          :attr:`BBBikeDownloader.URL<pydriosm.downloader.BBBikeDownloader.URL>`
          as the default ``url``.
        - The ``url`` used to default to
          ``'https://raw.githubusercontent.com/wosch/bbbike-world/world/etc/cities.txt'``, which
          has been unavailable.

    **Examples**::

        >>> from pydriosm.downloader.web_parser import fetch_bbbike_cities
        >>> url = 'https://download.bbbike.org/osm/bbbike/'
        >>> cities = fetch_bbbike_cities(url)

    .. seealso::

        - Examples for :meth:`~pydriosm.downloader.BBBikeDownloader.get_bbbike_cities`.
    """

    try:  # url = 'https://download.bbbike.org/osm/bbbike/'
        response = requests.get(url, headers=fake_requests_headers(), timeout=10)
        if raise_error:
            response.raise_for_status()
        elif not response.ok:
            return []  # Return empty list if we shouldn't raise error

        soup = bs4.BeautifulSoup(response.content, features='html.parser')
    except Exception as e:
        if raise_error:
            raise e
        return []

    # Find the table or the specific links directly
    links = soup.find_all('a')  # Directory listings are consistently <a> tags inside <tr> or <td>

    if not links and raise_error:
        raise ValueError(
            f"Could not find any links at '{url}'. The page structure might have changed.")

    cities = []
    for a in links:
        text = a.get_text(strip=True)
        # Filter: Must have text; Not parent dir
        if text and not text.startswith((".", "Parent")):
            cities.append(text.rstrip("/"))

    return cities


def fetch_bbbike_subregion_index(url, raise_error=True):
    # noinspection PyShadowingNames
    """
    Fetch the geographic subregion catalog index from BBBike.

    Parses a BBBike data directory page to extract subregion names, modification dates,
    file sizes, and full download URLs.

    :param url: URL of the BBBike data directory page.
    :type url: str
    :param raise_error: Whether to raise an HTTP exception if the request fails.
        Defaults to ``True``.
    :type raise_error: bool
    :return: A ``pandas.DataFrame`` containing the subregion index, or ``None`` if parsing fails.
    :rtype: pandas.DataFrame | None

    **Examples**::

        >>> from pydriosm.downloader.web_parser import fetch_bbbike_subregion_index
        >>> url = 'https://download.bbbike.org/osm/bbbike/'
        >>> fetch_bbbike_subregion_index(url)

    .. seealso::

        - Examples for the method
          :meth:`~pydriosm.downloader.BBBikeDownloader.get_subregion_index`.
    """

    # url='https://download.bbbike.org/osm/bbbike/'
    with requests.get(url, headers=fake_requests_headers()) as response:
        if raise_error:
            response.raise_for_status()
        elif not response.ok:
            return None
        soup = bs4.BeautifulSoup(response.content, features='html.parser')

    thead = soup.find('thead')
    tbody = soup.find('tbody')

    if not thead or not tbody:
        return None

    ths = [th.text.strip().lower().replace(' ', '_') for th in thead.find_all('th')]
    trs = tbody.find_all('tr')

    if not trs:
        return None

    data: pd.DataFrame = parse_tr(trs=trs, ths=ths, as_dataframe=True)
    if not data.empty:
        data = data.drop(index=0, errors='ignore').reset_index(drop=True)

    for col in ['size', 'type']:
        if col in data.columns and data[col].nunique() == 1:
            data = data.drop(columns=[col])

    if 'name' in data.columns:
        data['name'] = data['name'].astype(str).str.rstrip('/').str.strip()
    if 'last_modified' in data.columns:
        data['last_modified'] = pd.to_datetime(data['last_modified'])

    urls = []
    for tr in trs[1:]:
        a_tag = tr.find('a', href=True)
        urls.append(urllib.parse.urljoin(url, a_tag['href']) if a_tag else None)

    if len(urls) == len(data):
        data['url'] = urls
    else:
        all_a_tags = soup.find_all('a')[1:]
        data['url'] = [urllib.parse.urljoin(url, a.get('href')) for a in all_a_tags][:len(data)]

    return data


def fetch_bbbike_city_poly(poly_url, raise_error=True):
    # noinspection PyShadowingNames
    """
    Fetches and parses a .poly file from BBBike to a shapely Polygon.

    :param poly_url: URL to the .poly file (e.g. from download.bbbike.org)
    :type poly_url: str
    :param raise_error: whether to raise an exception if the request fails, defaults to True
    :type raise_error: bool
    :return: a polygon representing the city's boundaries
    :rtype: shapely.Polygon

    **Examples**::

        >>> from pydriosm.downloader.web_parser import fetch_bbbike_city_poly
        >>> poly_url = 'https://download.bbbike.org/osm/bbbike/Aachen/Aachen.poly'
        >>> aachen_poly = fetch_bbbike_city_poly(poly_url)
        >>> type(aachen_poly)
        shapely.geometry.polygon.Polygon
        >>> print(aachen_poly)
        POLYGON ((5.88 50.6, 6.58 50.6, 6.58 50.99, 5.88 50.99, 5.88 50.6))
    """

    # poly_url = 'https://download.bbbike.org/osm/bbbike/Aachen/Aachen.poly'
    try:
        response = requests.get(poly_url, headers=fake_requests_headers(), timeout=10)
        if raise_error:
            response.raise_for_status()
        elif not response.ok:
            return None

        # Decode content and split into lines correctly
        lines = response.content.decode('utf-8').splitlines()

    except Exception as e:
        if raise_error:
            raise e
        return None

    # Osmosis polygon format:
    # Line 0: Name, Line 1: Polygon ID, Line 2 to -2: Coords, Line -1: END
    coords = []
    for line in lines:
        parts = line.strip().split()
        # Only process lines that have exactly two numbers (Longitude and Latitude)
        if len(parts) == 2:
            try:
                coords.append([float(x) for x in parts])
            except ValueError:
                continue  # Skip lines that aren't numeric (like the header or "END")

    return shapely.geometry.Polygon(coords)  # (ll, lr, ur, ul)


def fetch_bbbike_cities_poly(url, max_workers=10, raise_error=True):
    # noinspection PyShadowingNames
    """
    Fetches poly information of all cities available on the BBBike download server.

    :param url: The base URL of the BBBike download server.
    :type url: str
    :param max_workers: Number of parallel threads to use. Defaults to ``10``.
    :type max_workers: int
    :param raise_error: Whether to raise an exception if a request fails. Defaults to ``True``.
    :type raise_error: bool
    :return: A DataFrame containing poly information of BBBike cities, i.e. geographic (sub)regions.
    :rtype: pandas.DataFrame

    **Examples**::

        >>> from pydriosm.downloader.web_parser import fetch_bbbike_cities_poly
        >>> url = 'https://download.bbbike.org/osm/bbbike/'
        >>> bbbike_cities_poly = fetch_bbbike_cities_poly(url)
        >>> bbbike_cities_poly.head()
                  name                                           geometry
        0       Aachen  POLYGON ((5.88 50.6, 6.58 50.6, 6.58 50.99, 5....
        1       Aarhus  POLYGON ((9.82 55.99, 10.37 55.99, 10.37 56.29...
        2     Adelaide  POLYGON ((138.46 -35.03, 138.74 -35.03, 138.74...
        3  Albuquerque  POLYGON ((-106.8 35, -106.47 35, -106.47 35.22...
        4   Alexandria  POLYGON ((29.7 31.02, 30.21 31.02, 30.21 31.34...

    .. seealso::

        - Examples for the method
          :meth:`~pydriosm.downloader.BBBikeDownloader.get_coordinates_of_cities`.
    """

    # Fetch the data of BBBike cities
    subregion_index: pd.DataFrame = fetch_bbbike_subregion_index(url=url, raise_error=raise_error)

    def _get_poly(row):
        """Helper to construct URL and fetch the polygon."""
        city_url = row['url']
        city_name = city_url.rstrip('/').split('/')[-1]
        poly_url = urllib.parse.urljoin(city_url, f"{city_name}.poly")

        # Returns (index, polygon) to maintain order during threading
        return row.name, fetch_bbbike_city_poly(poly_url, raise_error=False)

    # Convert the DataFrame rows to a list of dicts/tuples for the executor
    rows = [row for _, row in subregion_index.iterrows()]

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        # map ensures we can process them as they complete
        results = list(executor.map(_get_poly, rows))

    # Reconstruct DataFrame, sorting it by index to ensure name and geometry match correctly
    results.sort(key=lambda x: x[0])
    geometries = [res[1] for res in results]

    cities_poly = pd.DataFrame({'name': subregion_index['name'], 'geometry': geometries})

    return cities_poly


def fetch_bbbike_valid_subregion_names(cls_instance):
    """
    Fetches a list of names of all geographic (sub)regions.

    :return: a list of geographic (sub)region names available on BBBike free download server
    :rtype: list
    """

    # subregion_names = list(cls_instance.get_names_of_cities())
    subregion_catalogue = cls_instance.get_subregion_index(confirmation_required=False)
    subregion_names = subregion_catalogue['name'].to_list()

    return subregion_names


def _parse_bbbike_tag_a(a, url):
    """
    Parse an <a> tag of a download link.

    :param a: <a> tag of a download link
    :type a: bs4.element.Tag
    :param url: URL of the web page of a subregion
    :type url: str
    :return: data contained in the <a> tag
    :rtype: list
    """

    href = a.attrs.get('href')
    filename, download_url = os.path.basename(href), urllib.parse.urljoin(url, href)

    if not a.has_attr('title'):
        file_format, file_size, last_update = 'Poly', None, None

    else:
        # File type and size
        if a.attrs.get('class') == ['download_link']:
            file_format, file_size = [
                y.strip() if isinstance(y, str) else y.get_text(strip=True) for y in a.contents]
        else:
            file_format, file_size = 'Txt', None
        # Date and time
        last_update = pd.to_datetime(re.sub(r'last update: ?', '', a.attrs.get('title')))

    parsed_dat = [filename, download_url, file_format, file_size, last_update]

    return parsed_dat


def fetch_bbbike_sub_catalogue(subregion_name, url, raise_error=True):
    """
    Fetches the BBBike data catalogue of a specific subregion.

    :param subregion_name: The subregion name.
    :type subregion_name: str
    :param url: The URL of the subregion webpage.
    :type url: str
    :param raise_error: If ``True``, raise the error if there is any.
    :type raise_error: bool
    :return: BBBike data catalogue of the specified subregion.
    :rtype: pandas.DataFrame

    subregion_name = 'Birmingham'
    url = 'https://download.bbbike.org/osm/bbbike/'
    sub_catalogue = fetch_sub_catalogue(subregion_name, url)
    """

    url = urllib.parse.urljoin(url, subregion_name + '/')

    with requests.get(url=url, headers=fake_requests_headers()) as response:
        if raise_error:
            response.raise_for_status()
        soup = bs4.BeautifulSoup(markup=response.content, features='html.parser')

    download_link_a_tags = soup.find_all('a', attrs={'class': ['download_link', 'small']})

    sub_catalogue = pd.DataFrame(_parse_bbbike_tag_a(x, url) for x in download_link_a_tags)
    sub_catalogue.columns = ['filename', 'url', 'data_type', 'size', 'last_update']

    return sub_catalogue


def fetch_bbbike_catalogue(cls_instance, verbose=False):
    """
    Fetches a dict-type index of available formats, data types and a download catalogue.

    :param cls_instance:
    :type cls_instance:
    :param verbose:
    :type verbose: bool | int
    :return: a list of available formats, a list of available data types and
        a dictionary of download catalogue
    :rtype: dict
    """

    subregion_names = cls_instance.get_valid_subregion_names()

    catalogue = []
    for subregion_name in subregion_names:
        if verbose == 2:
            print(f'  "{subregion_name}"', end=" ... ")

        sub_catalogue = fetch_bbbike_sub_catalogue(
            subregion_name=subregion_name, url=cls_instance.URL)

        if sub_catalogue is None:
            raise Exception
        else:
            if verbose == 2:
                print("Done.")
            catalogue.append(sub_catalogue)

    subregion_name = subregion_names[0]
    subregion_catalogue = catalogue[0]

    # Available file formats
    file_format = [
        re.sub('{}|CHECKSUM'.format(subregion_name), '', f)
        for f in subregion_catalogue['filename']]

    # Available data types
    data_type = subregion_catalogue['data_type'].to_list()

    download_index = {
        'FileFormat': [x.replace(".osm", "", 1) for x in file_format[:-2]],
        'DataType': data_type[:-2],
        'Catalogue': dict(zip(subregion_names, catalogue)),
    }

    return download_index

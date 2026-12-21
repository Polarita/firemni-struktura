"""Společný hlasový adresář pro profil, telefonní službu a ústřednu."""
import hashlib
import json
import re

# Klapka, zobrazované jméno, systémová role, pracovní náplň, oddělení.
AI_DIRECTORY: list[tuple[str, str, str, str, str]] = [
    ("3101", "Marek Kovář", "ceo", "Výkonný ředitel provozu (CEO)", "11"),
    ("3201", "Tomáš Dvořák", "marketing", "Marketing a kampaně", "12"),
    ("3202", "Klára Novotná", "obsah-geo", "Obsah, SEO a GEO", "12"),
    ("3301", "Jakub Černý", "eshop", "Správce e-shopu a obchodu", "13"),
    ("3302", "Petra Veselá", "nakupci", "Nákupčí a skladová logistika", "13"),
    ("3401", "Pavel Horák", "projektant", "Projektant elektro", "14"),
    ("3402", "Radek Beneš", "rozpoctar", "Rozpočtář a kalkulace", "14"),
    ("3403", "Lukáš Král", "revizak", "Podpora revizí elektro", "14"),
    ("3404", "Martin Pokorný", "skolitel", "Školitel Akademie Polarita", "14"),
    ("3405", "Lucie Krejčová", "zakazky", "Koordinace zakázek a spisů", "14"),
    ("3501", "Tereza Jelínková", "pravni-specialista", "Právní a smluvní podpora", "15"),
    ("3502", "Zdeněk Fiala", "normovac", "Metodik technických norem", "15"),
    ("3601", "Eva Kučerová", "ucetni", "Účetní a fakturační agenda", "16"),
    ("3602", "Anna Sedláčková", "tajemnik", "Tajemnice, podatelna a recepce", "16"),
    ("3701", "Ondřej Němec", "programator", "Programátor a integrace", "17"),
    ("3702", "Filip Urban", "webmaster", "Webmaster", "17"),
    ("3703", "Michal Vlček", "spravce-site", "Správce sítě a infrastruktury", "17"),
    ("3704", "Roman Hájek", "klicnik", "Bezpečnost a správa přístupů (SecOps)", "17"),
    ("3705", "Viktor Šimek", "ai-provoz", "Správce ai provozu a registru hlídek", "17"),
    ("3801", "Šárka Benešová", "personalista", "Personalistika, BOZP a flotila", "18"),
]


def routing(rows):
    by_role = {}
    extensions = set()
    for extension, name, role, description, department in rows:
        if (not re.fullmatch(r"3[1-8][0-9]{2}", extension) or extension in extensions
                or not name.strip() or not role or role in by_role):
            raise ValueError("Chybná klapka nebo nejednoznačná role v hlasovém adresáři.")
        by_role[role] = extension
        extensions.add(extension)
    if "tajemnik" not in by_role:
        raise ValueError("V adresáři chybí role recepce.")
    return by_role


BY_ROLE = routing(AI_DIRECTORY)
RECEPTION = BY_ROLE["tajemnik"]
NAMES = {ext: name for ext, name, *_ in AI_DIRECTORY}
# Rozpozná nesoulad verzí během nasazování. Autentizaci služby zajišťuje její token.
VERSION = hashlib.sha256(json.dumps(sorted(AI_DIRECTORY)).encode()).hexdigest()

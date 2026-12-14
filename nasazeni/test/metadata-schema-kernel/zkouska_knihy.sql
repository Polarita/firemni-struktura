\set ON_ERROR_STOP on
BEGIN;
DO $test$
DECLARE
    kod text := polarita_test_spisy.zaloz(gen_random_uuid(),101)->>'case_id';
    cizi text := polarita_test_spisy.zaloz(gen_random_uuid(),101)->>'case_id';
    kod_r4 text := polarita_test_spisy.zaloz(gen_random_uuid(),101)->>'case_id';
    id uuid := gen_random_uuid();
    id_ke_kontrole uuid := gen_random_uuid();
    id_faktura uuid := gen_random_uuid();
    id_platna uuid := gen_random_uuid();
    otisk text := repeat('1',64);
    dnes date := (now() AT TIME ZONE 'Europe/Prague')::date;
    vysledek text;
BEGIN
    PERFORM polarita_test_spisy.prijmi_sanon(kod,id,otisk,42);
    IF polarita_test_spisy.zapis_revizi(kod,'TEST','R1',id,dnes-3,dnes,dnes+1) <> 'doklad'
    THEN RAISE EXCEPTION 'Přijata příloha v karanténě'; END IF;
    -- R4: příloha ve stavu ke-kontrole nesmí založit termín revize ani blokovat skutečnou revizi
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_ke_kontrole,repeat('3',64),42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_ke_kontrole,kod_r4,repeat('3',64),repeat('4',64),2,'ke-kontrole')
    THEN RAISE EXCEPTION 'Chybná příprava ke-kontrole'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R1',id_ke_kontrole,dnes-3,dnes,dnes) <> 'doklad'
    THEN RAISE EXCEPTION 'Přijata neověřená příloha ve stavu ke-kontrole'; END IF;
    -- R4: faktura (ani po dokončeném OCR) nesmí založit termín revize ani blokovat skutečnou revizi
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_faktura,repeat('5',64),42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_faktura,kod_r4,repeat('5',64),repeat('6',64),3,'ocr-hotovo')
    THEN RAISE EXCEPTION 'Chybná příprava faktury'; END IF;
    IF NOT polarita_test_spisy.oznac_druh_sanonu(id_faktura,kod_r4,'faktura')
    THEN RAISE EXCEPTION 'Nepodařilo se označit druh faktura'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R1',id_faktura,dnes-3,dnes,dnes) <> 'doklad'
    THEN RAISE EXCEPTION 'Přijata faktura jako revizní zpráva'; END IF;
    -- Následná skutečná revizní zpráva pro stejný den a zařízení musí projít bez kolize
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_platna,repeat('7',64),42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_platna,kod_r4,repeat('7',64),repeat('8',64),4,'ocr-hotovo')
    THEN RAISE EXCEPTION 'Chybná příprava platné revizní zprávy'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R1',id_platna,dnes-3,dnes,dnes+30) <> 'ulozeno'
    THEN RAISE EXCEPTION 'Skutečná revizní zpráva narazila na kolizi po zamítnuté příloze'; END IF;
    IF NOT polarita_test_spisy.uzavri_ocr(id,kod,otisk,repeat('2',64),1,'ocr-hotovo')
    THEN RAISE EXCEPTION 'Chybná příprava testovacích dat'; END IF;
    IF polarita_test_spisy.zapis_revizi(cizi,'TEST','R1',id,dnes-3,dnes,dnes+1) <> 'doklad'
       OR polarita_test_spisy.zapis_revizi(kod,'TEST','R1',id,dnes+1,dnes+2,dnes+3) <> 'datum'
       OR polarita_test_spisy.zapis_revizi(kod,'TEST','R1',id,dnes-3,dnes+2,dnes+1) <> 'datum'
    THEN RAISE EXCEPTION 'Přijaty chybné údaje'; END IF;
    FOR i IN 1..2 LOOP
        IF polarita_test_spisy.zapis_revizi(kod,'TEST','R1',id,dnes-3,dnes,dnes) <> 'ulozeno'
        THEN RAISE EXCEPTION 'Nepodařilo se opakovat zápis'; END IF;
    END LOOP;
    IF polarita_test_spisy.zapis_revizi(kod,'TEST','R1',id,dnes-3,dnes,dnes+5) <> 'kolize'
    THEN RAISE EXCEPTION 'Změna zapsané revize'; END IF;
    PERFORM polarita_test_spisy.zapis_revizi(kod,'TEST','R2',id,dnes-3,dnes-2,dnes-1);
    PERFORM polarita_test_spisy.zapis_revizi(kod,'TEST','R3',id,dnes-3,dnes+2,dnes+3);
    PERFORM polarita_test_spisy.zapis_revizi(kod,'TEST','R3',id,dnes-6,dnes-5,dnes-4);
    SELECT string_agg(stav,',' ORDER BY zarizeni) INTO vysledek FROM polarita_test_spisy.kniha_objektu WHERE case_id=kod;
    IF vysledek IS DISTINCT FROM 'blizi-se,po-lhute,ve-lhute' THEN RAISE EXCEPTION 'Chybný semafor %',vysledek; END IF;
    IF (SELECT count(*) FROM polarita_test_spisy.casova_osa WHERE case_id=kod) <> 7
       OR (SELECT count(*) FROM polarita_test_spisy.casova_osa WHERE case_id=cizi) <> 1
    THEN RAISE EXCEPTION 'Ztracená nebo cizí událost na kartě'; END IF;
    SELECT pozice INTO STRICT vysledek FROM polarita_test_spisy.casova_osa WHERE case_id=kod AND druh='ocr-hotovo';
    PERFORM polarita_test_spisy.uzavri_ocr(id,kod,otisk,repeat('2',64),1,'ocr-hotovo');
    IF NOT EXISTS (SELECT FROM polarita_test_spisy.casova_osa WHERE case_id=kod AND druh='ocr-hotovo' AND pozice=vysledek)
    THEN RAISE EXCEPTION 'Opakované OCR přepsalo čas dokončení'; END IF;
    -- Starší archivované přílohy nemají zaznamenaný čas dokončení.
    UPDATE polarita_test_spisy.prijem_sanonu SET uzavreno=NULL WHERE priloha=id;
    PERFORM polarita_test_spisy.uzavri_ocr(id,kod,otisk,repeat('2',64),1,'ocr-hotovo');
    IF EXISTS (SELECT FROM polarita_test_spisy.casova_osa WHERE case_id=kod AND druh='ocr-hotovo')
    THEN RAISE EXCEPTION 'Smyšlený čas historické události'; END IF;
    -- Jeden okamžik převzetí může mít i více příloh, než se vejde na stránku.
    INSERT INTO polarita_test_spisy.prijem_sanonu(priloha,spis,otisk,bajtu,prijato)
    SELECT gen_random_uuid(),k.pozadavek,repeat('1',64),42,now() + interval '1 day'
    FROM polarita_test_spisy.karty k CROSS JOIN generate_series(1,27) WHERE k.case_id=kod;
    SELECT pozice INTO STRICT vysledek FROM polarita_test_spisy.casova_osa
        WHERE case_id=kod ORDER BY pozice DESC LIMIT 1 OFFSET 19;
    IF (SELECT count(DISTINCT pozice) FROM polarita_test_spisy.casova_osa WHERE case_id=kod AND pozice < vysledek) <> 13
    THEN RAISE EXCEPTION 'Ztracené souběžné události při stránkování'; END IF;
    IF NOT has_table_privilege('pol_metadata_api','polarita_test_spisy.casova_osa','SELECT')
       OR has_table_privilege('pol_metadata_api','polarita_test_spisy.casova_osa','INSERT')
    THEN RAISE EXCEPTION 'Chybná oprávnění časové osy'; END IF;
    IF has_function_privilege('pol_metadata_read','polarita_test_spisy.zapis_revizi(text,text,text,uuid,date,date,date)','EXECUTE')
       OR has_table_privilege('pol_metadata_api','polarita_test_spisy.revize_objektu','UPDATE')
    THEN RAISE EXCEPTION 'Nadměrná oprávnění'; END IF;
END $test$;
ROLLBACK;

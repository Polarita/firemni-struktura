\set ON_ERROR_STOP on
BEGIN;
DO $test$
DECLARE
    run_salt text := gen_random_uuid()::text || ':' || clock_timestamp()::text;
    kod text := polarita_test_spisy.zaloz(gen_random_uuid(),101)->>'case_id';
    cizi text := polarita_test_spisy.zaloz(gen_random_uuid(),101)->>'case_id';
    kod_r4 text := polarita_test_spisy.zaloz(gen_random_uuid(),101)->>'case_id';
    id uuid := gen_random_uuid();
    id_r2 uuid := gen_random_uuid();
    id_r3 uuid := gen_random_uuid();
    id_r3_stara uuid := gen_random_uuid();
    id_ke_kontrole uuid := gen_random_uuid();
    id_bez_typu uuid := gen_random_uuid();
    id_legacy uuid := gen_random_uuid();
    id_faktura uuid := gen_random_uuid();
    id_platna uuid := gen_random_uuid();
    id_cizi_stejne_sha uuid := gen_random_uuid();
    id_oprava_v2 uuid := gen_random_uuid();
    id_oprava_v3 uuid := gen_random_uuid();
    id_vice uuid := gen_random_uuid();
    v1_id uuid;
    v2_id uuid;
    v2_nahrazuje uuid;
    aktivni_verze integer;
    aktivni_platnost date;
    pocet_verzi integer;
    -- Unikátní SHA-256 otisky pro každý běh (opakovatelnost bez kolizí se staršími daty v DB)
    sha_id_in text := md5(run_salt || ':id_in:a') || md5(run_salt || ':id_in:b');
    sha_id_out text := md5(run_salt || ':id_out:a') || md5(run_salt || ':id_out:b');
    sha_kk_in text := md5(run_salt || ':kk_in:a') || md5(run_salt || ':kk_in:b');
    sha_kk_out text := md5(run_salt || ':kk_out:a') || md5(run_salt || ':kk_out:b');
    sha_bt_in text := md5(run_salt || ':bt_in:a') || md5(run_salt || ':bt_in:b');
    sha_bt_out text := md5(run_salt || ':bt_out:a') || md5(run_salt || ':bt_out:b');
    sha_leg_in text := md5(run_salt || ':leg_in:a') || md5(run_salt || ':leg_in:b');
    sha_leg_out text := md5(run_salt || ':leg_out:a') || md5(run_salt || ':leg_out:b');
    sha_fak_in text := md5(run_salt || ':fak_in:a') || md5(run_salt || ':fak_in:b');
    sha_fak_out text := md5(run_salt || ':fak_out:a') || md5(run_salt || ':fak_out:b');
    sha_pl_in text := md5(run_salt || ':pl_in:a') || md5(run_salt || ':pl_in:b');
    sha_pl_out text := md5(run_salt || ':pl_out:a') || md5(run_salt || ':pl_out:b');
    sha_v2_in text := md5(run_salt || ':v2_in:a') || md5(run_salt || ':v2_in:b');
    sha_v2_out text := md5(run_salt || ':v2_out:a') || md5(run_salt || ':v2_out:b');
    sha_v3_in text := md5(run_salt || ':v3_in:a') || md5(run_salt || ':v3_in:b');
    sha_v3_out text := md5(run_salt || ':v3_out:a') || md5(run_salt || ':v3_out:b');
    sha_vice_in text := md5(run_salt || ':vice_in:a') || md5(run_salt || ':vice_in:b');
    sha_vice_out text := md5(run_salt || ':vice_out:a') || md5(run_salt || ':vice_out:b');
    sha_r2_in text := md5(run_salt || ':r2_in:a') || md5(run_salt || ':r2_in:b');
    sha_r2_out text := md5(run_salt || ':r2_out:a') || md5(run_salt || ':r2_out:b');
    sha_r3_in text := md5(run_salt || ':r3_in:a') || md5(run_salt || ':r3_in:b');
    sha_r3_out text := md5(run_salt || ':r3_out:a') || md5(run_salt || ':r3_out:b');
    sha_r3s_in text := md5(run_salt || ':r3s_in:a') || md5(run_salt || ':r3s_in:b');
    sha_r3s_out text := md5(run_salt || ':r3s_out:a') || md5(run_salt || ':r3s_out:b');
    dnes date := (now() AT TIME ZONE 'Europe/Prague')::date;
    vysledek text;
BEGIN
    PERFORM polarita_test_spisy.prijmi_sanon(kod,id,sha_id_in,42);
    IF (SELECT druh_dokumentu FROM polarita_test_spisy.prijem_sanonu WHERE priloha=id) IS NOT NULL
       OR (SELECT druh_potvrzen FROM polarita_test_spisy.prijem_sanonu WHERE priloha=id)
    THEN RAISE EXCEPTION 'Výchozí druh_dokumentu není NULL nebo je automaticky potvrzen'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod,'TEST','R1',id,dnes-3,dnes,dnes+1) <> 'doklad'
    THEN RAISE EXCEPTION 'Přijata příloha v karanténě'; END IF;

    -- R4: příloha ve stavu ke-kontrole nesmí založit termín revize ani blokovat skutečnou revizi
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_ke_kontrole,sha_kk_in,42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_ke_kontrole,kod_r4,sha_kk_in,sha_kk_out,2,'ke-kontrole')
    THEN RAISE EXCEPTION 'Chybná příprava ke-kontrole'; END IF;
    IF NOT polarita_test_spisy.oznac_druh_sanonu(id_ke_kontrole,kod_r4,'revizni-zprava')
    THEN RAISE EXCEPTION 'Nepodařilo se označit druh u ke-kontrole'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R1',id_ke_kontrole,dnes-3,dnes,dnes) <> 'doklad'
    THEN RAISE EXCEPTION 'Přijata neověřená příloha ve stavu ke-kontrole'; END IF;

    -- R4: dokument s ocr-hotovo BEZ zadaného typu (druh_dokumentu IS NULL) NESMÍ založit platný termín
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_bez_typu,sha_bt_in,42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_bez_typu,kod_r4,sha_bt_in,sha_bt_out,9,'ocr-hotovo')
    THEN RAISE EXCEPTION 'Chybná příprava neklasifikovaného dokumentu'; END IF;
    IF (SELECT druh_dokumentu FROM polarita_test_spisy.prijem_sanonu WHERE priloha=id_bez_typu) IS NOT NULL
    THEN RAISE EXCEPTION 'Neklasifikovaný dokument dostal výchozí typ místo NULL'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R1',id_bez_typu,dnes-3,dnes,dnes+30) <> 'doklad'
    THEN RAISE EXCEPTION 'Neklasifikovaný dokument bez typu založil platný termín revize'; END IF;
    IF EXISTS (SELECT 1 FROM polarita_test_spisy.kniha_objektu WHERE case_id=kod_r4)
    THEN RAISE EXCEPTION 'Neklasifikovaný dokument se objevil v kniha_objektu'; END IF;

    -- R4: historický legacy-auto záznam (druh_potvrzen = false) nesmí bez potvrzení technika založit termín
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_legacy,sha_leg_in,42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_legacy,kod_r4,sha_leg_in,sha_leg_out,10,'ocr-hotovo')
    THEN RAISE EXCEPTION 'Chybná příprava legacy záznamu'; END IF;
    UPDATE polarita_test_spisy.prijem_sanonu
       SET druh_dokumentu = 'revizni-zprava', druh_potvrzen = false, druh_zdroj = 'legacy-auto'
     WHERE priloha = id_legacy;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R1',id_legacy,dnes-3,dnes,dnes+30) <> 'doklad'
    THEN RAISE EXCEPTION 'Nepotvrzený legacy-auto záznam založil termín bez schválení technika'; END IF;

    -- R4: faktura (ani po dokončeném OCR) nesmí založit termín revize ani blokovat skutečnou revizi
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_faktura,sha_fak_in,42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_faktura,kod_r4,sha_fak_in,sha_fak_out,3,'ocr-hotovo')
    THEN RAISE EXCEPTION 'Chybná příprava faktury'; END IF;
    IF NOT polarita_test_spisy.oznac_druh_sanonu(id_faktura,kod_r4,'faktura')
    THEN RAISE EXCEPTION 'Nepodařilo se označit druh faktura'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R1',id_faktura,dnes-3,dnes,dnes) <> 'doklad'
    THEN RAISE EXCEPTION 'Přijata faktura jako revizní zpráva'; END IF;

    -- Následná skutečná revizní zpráva (explicitně potvrzená technikem) pro stejný den a zařízení projde
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_platna,sha_pl_in,42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_platna,kod_r4,sha_pl_in,sha_pl_out,4,'ocr-hotovo')
    THEN RAISE EXCEPTION 'Chybná příprava platné revizní zprávy'; END IF;
    IF NOT polarita_test_spisy.oznac_druh_sanonu(id_platna,kod_r4,'revizni-zprava')
    THEN RAISE EXCEPTION 'Nepodařilo se označit druh revizni-zprava'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R1',id_platna,dnes-3,dnes,dnes+30) <> 'ulozeno'
    THEN RAISE EXCEPTION 'Skutečná revizní zpráva narazila na kolizi po zamítnuté příloze'; END IF;

    -- Rozsah dokladu: tutéž přílohu bez vice_zarizeni nelze zapsat pro cizí zařízení R2 ani v jiném spisu se stejným SHA
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R2',id_platna,dnes-3,dnes,dnes+60) <> 'rozsah'
    THEN RAISE EXCEPTION 'Tatáž příloha bez vice_zarizeni prošla pro jiné zařízení R2'; END IF;
    PERFORM polarita_test_spisy.prijmi_sanon(cizi,id_cizi_stejne_sha,sha_pl_in,42);
    PERFORM polarita_test_spisy.uzavri_ocr(id_cizi_stejne_sha,cizi,sha_pl_in,sha_pl_out,502,'ocr-hotovo');
    PERFORM polarita_test_spisy.oznac_druh_sanonu(id_cizi_stejne_sha,cizi,'revizni-zprava');
    IF polarita_test_spisy.zapis_revizi(cizi,'OBJ2','Z2',id_cizi_stejne_sha,dnes-3,dnes,dnes+30) <> 'rozsah'
    THEN RAISE EXCEPTION 'Stejný SHA-256 doklad prošel v jiném spisu!'; END IF;

    -- Explicitní rozsah vice_zarizeni povolí jen vyjmenovaná zařízení pro STEJNÝ den provedení (jiný den -> rozsah!)
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_vice,sha_vice_in,42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_vice,kod_r4,sha_vice_in,sha_vice_out,11,'ocr-hotovo')
    THEN RAISE EXCEPTION 'Chybná příprava vícezařízové zprávy'; END IF;
    IF NOT polarita_test_spisy.oznac_druh_sanonu(id_vice,kod_r4,'revizni-zprava',true,ARRAY['M1','M2'])
    THEN RAISE EXCEPTION 'Nepodařilo se nastavit rozsah více zařízení'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','M1',id_vice,dnes-2,dnes,dnes+45) <> 'ulozeno'
       OR polarita_test_spisy.zapis_revizi(kod_r4,'TEST','M2',id_vice,dnes-2,dnes,dnes+45) <> 'ulozeno'
       OR polarita_test_spisy.zapis_revizi(kod_r4,'TEST','M3',id_vice,dnes-2,dnes,dnes+45) <> 'rozsah'
       OR polarita_test_spisy.zapis_revizi(kod_r4,'TEST','M1',id_vice,dnes-1,dnes,dnes+90) <> 'rozsah'
       OR polarita_test_spisy.zapis_revizi(kod_r4,'TEST','M2',id_vice,dnes-1,dnes,dnes+90) <> 'rozsah'
    THEN RAISE EXCEPTION 'Chybné vynucení explicitního rozsahu více zařízení nebo stejného dne provedení'; END IF;

    -- R4: řízená oprava revizní zprávy téhož dne -> verze 2, verze 1 zachována v historii, kniha_objektu používá v2
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_oprava_v2,sha_v2_in,42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_oprava_v2,kod_r4,sha_v2_in,sha_v2_out,5,'ocr-hotovo')
    THEN RAISE EXCEPTION 'Chybná příprava opravné revizní zprávy'; END IF;
    IF NOT polarita_test_spisy.oznac_druh_sanonu(id_oprava_v2,kod_r4,'revizni-zprava')
    THEN RAISE EXCEPTION 'Nepodařilo se označit druh opravné zprávy'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R1',id_oprava_v2,dnes-3,dnes+10,dnes+90) <> 'kolize'
    THEN RAISE EXCEPTION 'Tichý přepis téhož dne bez řízené opravy nebyl zablokován'; END IF;
    IF polarita_test_spisy.oprav_revizi(kod_r4,'TEST','R1',id_oprava_v2,dnes-3,dnes+10,dnes+90,'') <> 'duvod'
    THEN RAISE EXCEPTION 'Řízená oprava prošla bez důvodu'; END IF;
    IF polarita_test_spisy.oprav_revizi(kod_r4,'TEST','R1',id_oprava_v2,dnes-3,dnes+10,dnes+90,'Oprava lhůty po doplnění měření smyčky',1,NULL,'klic-v2') <> 'opraveno'
    THEN RAISE EXCEPTION 'Řízená oprava téhož dne selhala'; END IF;
    IF polarita_test_spisy.oprav_revizi(kod_r4,'TEST','R1',id_oprava_v2,dnes-3,dnes+10,dnes+90,'Oprava lhůty po doplnění měření smyčky',1,NULL,'klic-v2') <> 'jiz-opraveno'
    THEN RAISE EXCEPTION 'Opakovaná shodná oprava nevrátila jiz-opraveno'; END IF;
    IF polarita_test_spisy.oprav_revizi(kod_r4,'TEST','R1',id_oprava_v2,dnes-3,dnes+12,dnes+100,'Souběžná odlišná oprava',1,NULL,'klic-konflikt') <> 'konflikt'
    THEN RAISE EXCEPTION 'Zastaralá očekávaná verze nevrátila konflikt'; END IF;

    SELECT count(*) INTO pocet_verzi
    FROM polarita_test_spisy.kniha_objektu_historie
    WHERE case_id=kod_r4 AND objekt='TEST' AND zarizeni='R1' AND revize=dnes-3;
    IF pocet_verzi <> 2 THEN RAISE EXCEPTION 'Původní verze nebyla zachována v historii (počet=%)', pocet_verzi; END IF;
    SELECT revize_id INTO STRICT v1_id FROM polarita_test_spisy.kniha_objektu_historie
    WHERE case_id=kod_r4 AND objekt='TEST' AND zarizeni='R1' AND revize=dnes-3 AND verze=1 AND NOT je_aktualni_verze;
    SELECT verze, platnost, revize_id, nahrazuje_revizi_id
    INTO STRICT aktivni_verze, aktivni_platnost, v2_id, v2_nahrazuje
    FROM polarita_test_spisy.kniha_objektu
    WHERE case_id=kod_r4 AND objekt='TEST' AND zarizeni='R1';
    IF aktivni_verze <> 2 OR aktivni_platnost <> dnes+90 OR v2_nahrazuje <> v1_id OR v2_id = v1_id
    THEN RAISE EXCEPTION 'kniha_objektu nevybrala aktuální verzi 2 nebo chybí vazba nahrazuje_revizi_id'; END IF;

    -- Novější oprava v3 + opožděné opakování starší opravy v2 nesmí přepsat v3 zpět
    PERFORM polarita_test_spisy.prijmi_sanon(kod_r4,id_oprava_v3,sha_v3_in,42);
    IF NOT polarita_test_spisy.uzavri_ocr(id_oprava_v3,kod_r4,sha_v3_in,sha_v3_out,12,'ocr-hotovo')
       OR NOT polarita_test_spisy.oznac_druh_sanonu(id_oprava_v3,kod_r4,'revizni-zprava')
    THEN RAISE EXCEPTION 'Chybná příprava v3'; END IF;
    IF polarita_test_spisy.oprav_revizi(kod_r4,'TEST','R1',id_oprava_v3,dnes-3,dnes+20,dnes+150,'Novější úprava platnosti',2,v2_id,'klic-v3') <> 'opraveno'
    THEN RAISE EXCEPTION 'Novější oprava v3 selhala'; END IF;
    IF polarita_test_spisy.oprav_revizi(kod_r4,'TEST','R1',id_oprava_v2,dnes-3,dnes+10,dnes+90,'Opožděné opakování v2') <> 'konflikt'
    THEN RAISE EXCEPTION 'Opožděné opakování starší opravy přepsalo novější verzi v3'; END IF;
    SELECT verze, platnost INTO STRICT aktivni_verze, aktivni_platnost
    FROM polarita_test_spisy.kniha_objektu WHERE case_id=kod_r4 AND objekt='TEST' AND zarizeni='R1';
    IF aktivni_verze <> 3 OR aktivni_platnost <> dnes+150
    THEN RAISE EXCEPTION 'Opožděná oprava změnila platnost v3'; END IF;

    -- Přeznačení aktuální přílohy na fakturu ji vyřadí z knihy a umožní uložit náhradní revizi téhož dne jako verzi 4
    IF NOT polarita_test_spisy.oznac_druh_sanonu(id_oprava_v3,kod_r4,'faktura')
    THEN RAISE EXCEPTION 'Nepodařilo se přeznačit v3 na fakturu'; END IF;
    IF EXISTS (SELECT 1 FROM polarita_test_spisy.kniha_objektu WHERE case_id=kod_r4 AND objekt='TEST' AND zarizeni='R1')
    THEN RAISE EXCEPTION 'Přeznačená faktura zůstala v kniha_objektu'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod_r4,'TEST','R1',id_platna,dnes-3,dnes+25,dnes+180) <> 'ulozeno'
    THEN RAISE EXCEPTION 'Náhrada téhož dne po přeznačení předchozí přílohy na fakturu kolidovala'; END IF;
    SELECT verze, platnost INTO STRICT aktivni_verze, aktivni_platnost
    FROM polarita_test_spisy.kniha_objektu WHERE case_id=kod_r4 AND objekt='TEST' AND zarizeni='R1';
    IF aktivni_verze <> 4 OR aktivni_platnost <> dnes+180
    THEN RAISE EXCEPTION 'Náhrada po přeznačení nevytvořila verzi 4'; END IF;

    -- Původní testy na spisu `kod` (samostatná unikátní příloha pro každé zařízení/revizi)
    IF NOT polarita_test_spisy.uzavri_ocr(id,kod,sha_id_in,sha_id_out,1,'ocr-hotovo')
    THEN RAISE EXCEPTION 'Chybná příprava testovacích dat'; END IF;
    IF polarita_test_spisy.zapis_revizi(kod,'TEST','R1',id,dnes-3,dnes,dnes) <> 'doklad'
    THEN RAISE EXCEPTION 'Neklasifikovaný doklad prošel do knihy objektu'; END IF;
    IF NOT polarita_test_spisy.oznac_druh_sanonu(id,kod,'revizni-zprava')
    THEN RAISE EXCEPTION 'Nepodařilo se označit druh pro spis kod'; END IF;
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

    PERFORM polarita_test_spisy.prijmi_sanon(kod,id_r2,sha_r2_in,42);
    PERFORM polarita_test_spisy.uzavri_ocr(id_r2,kod,sha_r2_in,sha_r2_out,21,'ocr-hotovo');
    PERFORM polarita_test_spisy.oznac_druh_sanonu(id_r2,kod,'revizni-zprava');
    PERFORM polarita_test_spisy.prijmi_sanon(kod,id_r3,sha_r3_in,42);
    PERFORM polarita_test_spisy.uzavri_ocr(id_r3,kod,sha_r3_in,sha_r3_out,22,'ocr-hotovo');
    PERFORM polarita_test_spisy.oznac_druh_sanonu(id_r3,kod,'revizni-zprava');
    PERFORM polarita_test_spisy.prijmi_sanon(kod,id_r3_stara,sha_r3s_in,42);
    PERFORM polarita_test_spisy.uzavri_ocr(id_r3_stara,kod,sha_r3s_in,sha_r3s_out,23,'ocr-hotovo');
    PERFORM polarita_test_spisy.oznac_druh_sanonu(id_r3_stara,kod,'revizni-zprava');

    IF polarita_test_spisy.zapis_revizi(kod,'TEST','R2',id_r2,dnes-3,dnes-2,dnes-1) <> 'ulozeno'
       OR polarita_test_spisy.zapis_revizi(kod,'TEST','R3',id_r3,dnes-3,dnes+2,dnes+3) <> 'ulozeno'
       OR polarita_test_spisy.zapis_revizi(kod,'TEST','R3',id_r3_stara,dnes-6,dnes-5,dnes-4) <> 'ulozeno'
    THEN RAISE EXCEPTION 'Nepodařilo se zapsat samostatné revize R2/R3'; END IF;

    SELECT string_agg(stav,',' ORDER BY zarizeni) INTO vysledek FROM polarita_test_spisy.kniha_objektu WHERE case_id=kod;
    IF vysledek IS DISTINCT FROM 'blizi-se,po-lhute,ve-lhute' THEN RAISE EXCEPTION 'Chybný semafor %',vysledek; END IF;
    -- 1 spis + 4 prijmy + 4 ocr-hotovo + 4 revize = 13 událostí na časové ose
    IF (SELECT count(*) FROM polarita_test_spisy.casova_osa WHERE case_id=kod) <> 13
       OR (SELECT count(*) FROM polarita_test_spisy.casova_osa WHERE case_id=cizi) <> 3
    THEN RAISE EXCEPTION 'Ztracená nebo cizí událost na kartě'; END IF;
    SELECT pozice INTO STRICT vysledek FROM polarita_test_spisy.casova_osa WHERE case_id=kod AND druh='ocr-hotovo' AND dokument=1;
    PERFORM polarita_test_spisy.uzavri_ocr(id,kod,sha_id_in,sha_id_out,1,'ocr-hotovo');
    IF NOT EXISTS (SELECT FROM polarita_test_spisy.casova_osa WHERE case_id=kod AND druh='ocr-hotovo' AND dokument=1 AND pozice=vysledek)
    THEN RAISE EXCEPTION 'Opakované OCR přepsalo čas dokončení'; END IF;
    UPDATE polarita_test_spisy.prijem_sanonu SET uzavreno=NULL WHERE priloha=id;
    PERFORM polarita_test_spisy.uzavri_ocr(id,kod,sha_id_in,sha_id_out,1,'ocr-hotovo');
    IF EXISTS (SELECT FROM polarita_test_spisy.casova_osa WHERE case_id=kod AND druh='ocr-hotovo' AND dokument=1)
    THEN RAISE EXCEPTION 'Smyšlený čas historické události'; END IF;
    -- Jeden okamžik převzetí může mít i více příloh, než se vejde na stránku (unikátní otisky pro běh).
    INSERT INTO polarita_test_spisy.prijem_sanonu(priloha,spis,otisk,bajtu,prijato)
    SELECT gen_random_uuid(),k.pozadavek,md5(run_salt || ':pg:' || g) || md5(run_salt || ':pgb:' || g),42,now() + interval '1 day'
    FROM polarita_test_spisy.karty k CROSS JOIN generate_series(1,27) AS g WHERE k.case_id=kod;
    SELECT pozice INTO STRICT vysledek FROM polarita_test_spisy.casova_osa
        WHERE case_id=kod ORDER BY pozice DESC LIMIT 1 OFFSET 19;
    IF (SELECT count(DISTINCT pozice) FROM polarita_test_spisy.casova_osa WHERE case_id=kod AND pozice < vysledek) <> 19
    THEN RAISE EXCEPTION 'Ztracené souběžné události při stránkování'; END IF;
    IF NOT has_table_privilege('pol_metadata_api','polarita_test_spisy.casova_osa','SELECT')
       OR has_table_privilege('pol_metadata_api','polarita_test_spisy.casova_osa','INSERT')
    THEN RAISE EXCEPTION 'Chybná oprávnění časové osy'; END IF;
    IF has_function_privilege('pol_metadata_read','polarita_test_spisy.zapis_revizi(text,text,text,uuid,date,date,date)','EXECUTE')
       OR has_function_privilege('pol_metadata_read','polarita_test_spisy.oprav_revizi(text,text,text,uuid,date,date,date,text)','EXECUTE')
       OR has_function_privilege('pol_metadata_read','polarita_test_spisy.oprav_revizi(text,text,text,uuid,date,date,date,text,integer,uuid,text)','EXECUTE')
       OR has_function_privilege('pol_metadata_api','polarita_test_spisy._over_rozsah_a_zamkni_revizi(uuid,text,text,uuid,date)','EXECUTE')
       OR has_table_privilege('pol_metadata_api','polarita_test_spisy.revize_objektu','UPDATE')
    THEN RAISE EXCEPTION 'Nadměrná oprávnění'; END IF;
END $test$;
ROLLBACK;

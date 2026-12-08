<?php
/**
 * Idempotentni provisioning kurzu Elektro Akademie Polarita pro Moodle 5.3.1.
 *
 * Spousteni v kontejneru Akademie jako www-data:
 *   php8.4 /etc/polarita-akademie/akademie-napln-kurzy.php /etc/polarita-akademie/akademie-kurzy-data.json
 */

if (PHP_SAPI !== 'cli') {
    fwrite(STDERR, "Tento skript lze spoustet pouze z CLI.\n");
    exit(1);
}

$jsonPath = $argv[1] ?? '/etc/polarita-akademie/akademie-kurzy-data.json';
if (!is_file($jsonPath) || !is_readable($jsonPath)) {
    fwrite(STDERR, "Soubor s daty kurzu neexistuje nebo neni citelny: {$jsonPath}\n");
    exit(1);
}

$payload = json_decode((string)file_get_contents($jsonPath), true, 512, JSON_THROW_ON_ERROR);
if (!isset($payload['question_categories'], $payload['courses'])
        || !is_array($payload['question_categories'])
        || !is_array($payload['courses'])) {
    fwrite(STDERR, "Neplatna struktura JSON souboru: chybi question_categories nebo courses.\n");
    exit(1);
}

define('CLI_SCRIPT', true);
require '/opt/polarita-akademie/current/config.php';
require_once $CFG->dirroot . '/course/lib.php';
require_once $CFG->dirroot . '/course/modlib.php';
require_once $CFG->libdir . '/gradelib.php';
require_once $CFG->libdir . '/questionlib.php';
require_once $CFG->dirroot . '/question/engine/bank.php';
require_once $CFG->libdir . '/resourcelib.php';
require_once $CFG->libdir . '/completionlib.php';
require_once $CFG->dirroot . '/mod/quiz/lib.php';
require_once $CFG->dirroot . '/mod/quiz/locallib.php';
require_once $CFG->dirroot . '/mod/offlinequiz/lib.php';
require_once $CFG->dirroot . '/mod/offlinequiz/locallib.php';
require_once $CFG->dirroot . '/mod/offlinequiz/pdflib.php';

use mod_customcert\service\element_factory;
use mod_customcert\service\element_layout;
use mod_customcert\service\element_repository;
use mod_customcert\service\page_repository;
use mod_customcert\service\persistence_helper;

/**
 * Nastavi globalni parametry Moodle, hlavni stranku a skryje cvicny testovaci kurz.
 */
function polarita_configure_site(): void {
    global $CFG, $DB;

    set_config('enablecompletion', 1);
    set_config('enableavailability', 1);
    set_config('forcelogin', 0);

    $enrolEnabled = array_values(array_filter(
        array_map('trim', explode(',', (string)($CFG->enrol_plugins_enabled ?? '')))
    ));
    foreach (['manual', 'self'] as $pluginName) {
        if (!in_array($pluginName, $enrolEnabled, true)) {
            $enrolEnabled[] = $pluginName;
        }
    }
    set_config('enrol_plugins_enabled', implode(',', $enrolEnabled));
    \core_plugin_manager::reset_caches();

    set_config('frontpage', '6');
    set_config('frontpageloggedin', '6,0');

    $siteSummary = <<<'HTML'
<div class="polarita-akademie-intro">
  <p>Vítejte ve vzdělávacím portálu <strong>Elektro Akademie Polarita</strong> společnosti <strong>Polarita s.r.o.</strong></p>
  <p>Akademie poskytuje odbornou teoretickou přípravu, online přezkoušení a podklady k prezenčním zkouškám v těchto čtyřech programech:</p>
  <ul>
    <li><strong>Osoba poučená</strong> (<code>AKAD-POUCENA</code>) – vstupní a periodické školení bezpečnosti práce a první pomoci pro osoby poučené.</li>
    <li><strong>Elektrotechnik E2A</strong> (<code>AKAD-E2A-ELEKTRO</code>) – komplexní příprava a přezkoušení pro samostatnou činnost na elektrických zařízeních nn.</li>
    <li><strong>Vedoucí elektrotechnik E2A</strong> (<code>AKAD-E2A-VEDOUCI</code>) – příprava pro řízení činností, dohled, dozor, dokumentaci a provoz elektrických zařízení.</li>
    <li><strong>Online trenažér RT</strong> (<code>AKAD-TRENAZER-RT</code>) – neomezený zkušební trenažér a opakování pro uchazeče o osvědčení revizního technika.</li>
  </ul>
</div>
HTML;

    $site = $DB->get_record('course', ['id' => SITEID], '*', MUST_EXIST);
    $site->fullname = 'Elektro Akademie Polarita';
    $site->shortname = 'Akademie Polarita';
    $site->summary = $siteSummary;
    $site->summaryformat = FORMAT_HTML;
    $site->timemodified = time();
    $DB->update_record('course', $site);
    rebuild_course_cache((int)SITEID, true);

    $testCourse = $DB->get_record('course', ['shortname' => 'POL-TEST-AKADEMIE']);
    if ($testCourse && (int)$testCourse->visible !== 0) {
        update_course((object)[
            'id' => $testCourse->id,
            'visible' => 0,
        ]);
    }
}

/**
 * Idempotentne vytvori nebo aktualizuje kurz podle shortname a pripravi sekce.
 */
function polarita_ensure_course(array $courseData): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $existing = $DB->get_record('course', ['shortname' => $shortname]);

    $record = (object)[
        'idnumber' => $shortname,
        'shortname' => $shortname,
        'fullname' => (string)$courseData['name'],
        'summary' => (string)($courseData['summary'] ?? ''),
        'summaryformat' => FORMAT_PLAIN,
        'format' => 'topics',
        'enablecompletion' => 1,
        'visible' => 1,
        'showgrades' => 1,
    ];

    if (!$existing) {
        $record->category = core_course_category::get_default()->id;
        $record->numsections = 3;
        $course = create_course($record);
    } else {
        $record->id = $existing->id;
        $record->category = $existing->category;
        update_course($record);
        $course = $DB->get_record('course', ['id' => $existing->id], '*', MUST_EXIST);
    }

    course_create_sections_if_missing($course, [0, 1, 2, 3]);
    $sectionNames = [
        1 => 'Studijní materiály',
        2 => 'Ověření znalostí',
        3 => 'Osvědčení',
    ];
    foreach ($sectionNames as $secNum => $secTitle) {
        $sec = $DB->get_record('course_sections', ['course' => $course->id, 'section' => $secNum]);
        if ($sec && (string)$sec->name !== $secTitle) {
            course_update_section($course, $sec, ['name' => $secTitle]);
        }
    }

    return $course;
}

/**
 * Nastavi v kurzu enrol_manual (enabled) a enrol_self (enabled, klic, role student).
 */
function polarita_ensure_enrolments(stdClass $course, string $enrolKey, int $studentRoleId): void {
    global $DB;

    $manualPlugin = enrol_get_plugin('manual');
    if (!$manualPlugin) {
        throw new RuntimeException('Chybi plugin enrol_manual.');
    }
    $manualInstance = $DB->get_record('enrol', ['courseid' => $course->id, 'enrol' => 'manual']);
    if (!$manualInstance) {
        $manualId = $manualPlugin->add_default_instance($course);
        if (!$manualId) {
            $manualPlugin->add_instance($course, [
                'status' => ENROL_INSTANCE_ENABLED,
                'roleid' => $studentRoleId,
            ]);
        }
    } elseif ((int)$manualInstance->status !== ENROL_INSTANCE_ENABLED) {
        $manualPlugin->update_status($manualInstance, ENROL_INSTANCE_ENABLED);
    }

    $selfPlugin = enrol_get_plugin('self');
    if (!$selfPlugin) {
        throw new RuntimeException('Chybi plugin enrol_self.');
    }
    $selfInstance = $DB->get_record('enrol', ['courseid' => $course->id, 'enrol' => 'self']);
    if (!$selfInstance) {
        $selfId = $selfPlugin->add_default_instance($course);
        if (!$selfId) {
            $selfId = $selfPlugin->add_instance($course, [
                'status' => ENROL_INSTANCE_ENABLED,
                'roleid' => $studentRoleId,
                'password' => $enrolKey,
                'customint6' => 1,
            ]);
        }
        $selfInstance = $DB->get_record('enrol', ['id' => $selfId], '*', MUST_EXIST);
    }

    $update = clone $selfInstance;
    $update->status = ENROL_INSTANCE_ENABLED;
    $update->roleid = $studentRoleId;
    $update->password = $enrolKey;
    $update->customint6 = 1;
    $selfPlugin->update_instance($selfInstance, $update);
}

/**
 * Idempotentne vytvori nebo aktualizuje modul v kurzu podle cm.idnumber.
 */
function polarita_upsert_module(stdClass $course, string $type, string $idnumber, string $name, array $options = []): stdClass {
    global $DB;

    $existing = $DB->get_record('course_modules', ['course' => $course->id, 'idnumber' => $idnumber]);
    if (!$existing) {
        $data = (object)($options + [
            'course' => $course->id,
            'section' => 0,
            'visible' => 1,
            'modulename' => $type,
            'cmidnumber' => $idnumber,
            'name' => $name,
            'introeditor' => ['text' => '', 'format' => FORMAT_HTML, 'itemid' => 0],
        ]);
        $created = create_module($data);
        return get_coursemodule_from_id($type, $created->coursemodule, $course->id, false, MUST_EXIST);
    }

    $cm = get_coursemodule_from_id($type, $existing->id, $course->id, false, MUST_EXIST);
    list($cm, $context, $module, $data, $cw) = get_moduleinfo_data($cm, $course);
    foreach ($options as $field => $value) {
        $data->$field = $value;
    }
    $data->name = $name;
    $data->cmidnumber = $idnumber;
    if (!isset($options['visible'])) {
        $data->visible = $cm->visible;
    }
    update_moduleinfo($cm, $data, $course);

    return get_coursemodule_from_id($type, $cm->id, $course->id, false, MUST_EXIST);
}

/**
 * Idempotentne najde nebo vytvori modul qbank (bez zbytecneho preukladani).
 */
function polarita_ensure_qbank(stdClass $course, string $idnumber, string $name): stdClass {
    global $DB;

    $existing = $DB->get_record('course_modules', ['course' => $course->id, 'idnumber' => $idnumber]);
    if ($existing) {
        return get_coursemodule_from_id('qbank', $existing->id, $course->id, false, MUST_EXIST);
    }
    return polarita_upsert_module($course, 'qbank', $idnumber, $name, [
        'section' => 0,
        'visible' => 0,
    ]);
}

/**
 * Idempotentne naimportuje otazky ze vsech pozadovanych kategorii do kurzove mod_qbank.
 *
 * @return array{imported: int, total: int, by_category: array<string, list<array{entryid: int, questionid: int, code: string}>>}
 */
function polarita_import_questions(stdClass $bankCm, array $categoryCodes, array $categoriesByCode): array {
    global $DB;

    $bankContext = context_module::instance($bankCm->id);
    $defaultCat = question_get_default_category($bankContext->id, true);
    $imported = 0;
    $total = 0;
    $byCategory = [];

    $editor = static fn(string $html): array => ['text' => $html, 'format' => FORMAT_HTML];
    $empty = $editor('');
    $toHtml = static fn(string $plain): string => '<p>' . htmlspecialchars($plain, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8') . '</p>';

    foreach ($categoryCodes as $catCode) {
        if (!isset($categoriesByCode[$catCode])) {
            throw new RuntimeException("Neznama kategorie otazek: {$catCode}");
        }
        $catData = $categoriesByCode[$catCode];

        $qcat = $DB->get_record('question_categories', [
            'contextid' => $bankContext->id,
            'idnumber' => $catCode,
        ]);
        if (!$qcat) {
            $qcat = (object)[
                'name' => (string)$catData['name'],
                'contextid' => $bankContext->id,
                'info' => '',
                'infoformat' => FORMAT_HTML,
                'stamp' => make_unique_id_code(),
                'parent' => $defaultCat->parent,
                'sortorder' => 999,
                'idnumber' => $catCode,
            ];
            $qcat->id = $DB->insert_record('question_categories', $qcat);
        }

        $byCategory[$catCode] = [];
        foreach ($catData['questions'] as $q) {
            $qCode = (string)$q['code'];
            $entry = $DB->get_record_sql(
                "SELECT qbe.id
                   FROM {question_bank_entries} qbe
                   JOIN {question_categories} qc ON qc.id = qbe.questioncategoryid
                  WHERE qc.contextid = :contextid AND qbe.idnumber = :idnumber",
                ['contextid' => $bankContext->id, 'idnumber' => $qCode]
            );

            if ($entry) {
                $versions = $DB->get_records(
                    'question_versions',
                    ['questionbankentryid' => $entry->id, 'status' => 'ready'],
                    'version DESC',
                    '*',
                    0,
                    1
                );
                if (!$versions) {
                    throw new RuntimeException('Chybi dostupna verze otazky ' . $qCode);
                }
                $qid = (int)reset($versions)->questionid;
                $entryId = (int)$entry->id;
            } else {
                $answersEditor = [];
                $feedbacksEditor = [];
                $fractions = [];
                foreach ($q['answers'] as $ans) {
                    $answersEditor[] = $editor($toHtml((string)$ans['text']));
                    $feedbacksEditor[] = $editor($toHtml((string)($ans['feedback'] ?? '')));
                    $fractions[] = (float)$ans['fraction'];
                }

                $form = (object)[
                    'category' => (string)$qcat->id,
                    'name' => (string)$q['name'],
                    'idnumber' => $qCode,
                    'defaultmark' => 1,
                    'questiontext' => $editor($toHtml((string)$q['text'])),
                    'generalfeedback' => $empty,
                    'single' => 1,
                    'shuffleanswers' => 1,
                    'answernumbering' => 'abc',
                    'answer' => $answersEditor,
                    'feedback' => $feedbacksEditor,
                    'fraction' => $fractions,
                    'correctfeedback' => $empty,
                    'partiallycorrectfeedback' => $empty,
                    'incorrectfeedback' => $empty,
                ];
                $saved = question_bank::get_qtype('multichoice')->save_question(
                    (object)['qtype' => 'multichoice'],
                    $form
                );
                $qid = (int)$saved->id;
                $entryId = (int)$DB->get_field(
                    'question_versions',
                    'questionbankentryid',
                    ['questionid' => $qid],
                    MUST_EXIST
                );
                $imported++;
            }

            $total++;
            $byCategory[$catCode][] = [
                'entryid' => $entryId,
                'questionid' => $qid,
                'code' => $qCode,
            ];
        }
    }

    return [
        'imported' => $imported,
        'total' => $total,
        'by_category' => $byCategory,
    ];
}

/**
 * Rovnomerne (round-robin) vybere zadany pocet otazek napric kategoriemi.
 *
 * @return list<array{entryid: int, questionid: int, code: string}>
 */
function polarita_select_questions_balanced(array $categoryCodes, array $byCategory, int $targetCount): array {
    $selected = [];
    $seenEntries = [];
    $queues = [];
    foreach ($categoryCodes as $catCode) {
        $queues[] = array_values($byCategory[$catCode] ?? []);
    }

    $round = 0;
    while (count($selected) < $targetCount) {
        $addedInRound = false;
        foreach ($queues as $list) {
            if (isset($list[$round])) {
                $item = $list[$round];
                if (!isset($seenEntries[$item['entryid']])) {
                    $selected[] = $item;
                    $seenEntries[$item['entryid']] = true;
                    $addedInRound = true;
                    if (count($selected) >= $targetCount) {
                        break 2;
                    }
                }
            }
        }
        if (!$addedInRound) {
            break;
        }
        $round++;
    }

    if (count($selected) < $targetCount) {
        throw new RuntimeException(
            'Nedostatek otazek v kategoriich (' . implode(',', $categoryCodes) . '): pozadovano ' . $targetCount . ', nalezeno ' . count($selected)
        );
    }

    return $selected;
}

/**
 * Idempotentne vytvori nebo aktualizuje mod_page lekce.
 */
function polarita_ensure_lessons(stdClass $course, string $shortname, array $modules): int {
    $count = 0;
    foreach (array_values($modules) as $index => $mod) {
        $idx = $index + 1;
        $cmIdnumber = "{$shortname}-MOD-{$idx}";
        $html = (string)$mod['content_html'];
        polarita_upsert_module($course, 'page', $cmIdnumber, (string)$mod['name'], [
            'section' => 1,
            'visible' => 1,
            'display' => RESOURCELIB_DISPLAY_AUTO,
            'printintro' => 0,
            'printlastmodified' => 0,
            'contentformat' => FORMAT_HTML,
            'content' => $html,
            'page' => ['text' => $html, 'format' => FORMAT_HTML, 'itemid' => 0],
            'completion' => 2,
            'completionview' => 1,
        ]);
        $count++;
    }
    return $count;
}

/**
 * Idempotentne vytvori nebo aktualizuje online test (mod_quiz), naplni sloty bez duplicit a nastavi gradepass.
 */
function polarita_ensure_quiz(stdClass $course, array $courseData, array $byCategory): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $quizData = $courseData['quiz'];
    $isTrenazer = (($courseData['qualification_type'] ?? '') === 'trenazer');
    $behaviour = $isTrenazer ? 'immediatefeedback' : 'deferredfeedback';
    $passingPct = (float)$quizData['passing_grade_pct'];

    $quizOptions = [
        'section' => 2,
        'visible' => 1,
        'timeopen' => 0,
        'timeclose' => 0,
        'timelimit' => (int)$quizData['time_limit_minutes'] * 60,
        'overduehandling' => 'autosubmit',
        'graceperiod' => 0,
        'attempts' => (int)$quizData['attempts_allowed'],
        'grademethod' => QUIZ_GRADEHIGHEST,
        'decimalpoints' => 2,
        'questiondecimalpoints' => -1,
        'questionsperpage' => 1,
        'navmethod' => 'free',
        'shuffleanswers' => 1,
        'preferredbehaviour' => $behaviour,
        'grade' => 100.0,
        'gradepass' => $passingPct,
        'quizpassword' => '',
        'subnet' => '',
        'browsersecurity' => '-',
        'completion' => 2,
        'completionusegrade' => 1,
        'completionpassgrade' => 1,
        // Review options pro quiz_process_options().
        'attemptduring' => $isTrenazer ? 1 : 0,
        'correctnessduring' => $isTrenazer ? 1 : 0,
        'marksduring' => $isTrenazer ? 1 : 0,
        'specificfeedbackduring' => $isTrenazer ? 1 : 0,
        'generalfeedbackduring' => $isTrenazer ? 1 : 0,
        'rightanswerduring' => $isTrenazer ? 1 : 0,
        'overallfeedbackduring' => 0,
        'attemptimmediately' => 1,
        'correctnessimmediately' => 1,
        'marksimmediately' => 1,
        'specificfeedbackimmediately' => 1,
        'generalfeedbackimmediately' => 1,
        'rightanswerimmediately' => $isTrenazer ? 1 : 0,
        'overallfeedbackimmediately' => 1,
        'attemptopen' => 1,
        'correctnessopen' => 1,
        'marksopen' => 1,
        'specificfeedbackopen' => 1,
        'generalfeedbackopen' => 1,
        'rightansweropen' => $isTrenazer ? 1 : 0,
        'overallfeedbackopen' => 1,
        'attemptclosed' => 1,
        'correctnessclosed' => 1,
        'marksclosed' => 1,
        'specificfeedbackclosed' => 1,
        'generalfeedbackclosed' => 1,
        'rightanswerclosed' => $isTrenazer ? 1 : 0,
        'overallfeedbackclosed' => 1,
    ];

    $cm = polarita_upsert_module($course, 'quiz', "{$shortname}-QUIZ", (string)$quizData['name'], $quizOptions);
    $quiz = $DB->get_record('quiz', ['id' => $cm->instance], '*', MUST_EXIST);
    $quiz->cmid = $cm->id;

    // Zkontroluj existujici sloty v quiz_slots + question_references pred pridanim.
    $existingSlots = $DB->get_records_sql(
        "SELECT qs.id, qs.slot, qr.questionbankentryid
           FROM {quiz_slots} qs
           LEFT JOIN {question_references} qr
             ON qr.itemid = qs.id AND qr.component = 'mod_quiz' AND qr.questionarea = 'slot'
          WHERE qs.quizid = :quizid
          ORDER BY qs.slot ASC",
        ['quizid' => $quiz->id]
    );

    $existingEntries = [];
    foreach ($existingSlots as $slotRow) {
        if (!empty($slotRow->questionbankentryid)) {
            $existingEntries[(int)$slotRow->questionbankentryid] = true;
        }
    }

    $currentCount = count($existingSlots);
    $targetCount = (int)$quizData['question_count'];
    $addedAny = false;

    if ($currentCount < $targetCount) {
        $candidates = polarita_select_questions_balanced($quizData['categories'], $byCategory, $targetCount);
        foreach ($candidates as $item) {
            if ($currentCount >= $targetCount) {
                break;
            }
            if (isset($existingEntries[$item['entryid']])) {
                continue;
            }
            if (quiz_add_quiz_question($item['questionid'], $quiz) !== false) {
                $existingEntries[$item['entryid']] = true;
                $currentCount++;
                $addedAny = true;
            }
        }
    }

    if ($addedAny) {
        quiz_delete_previews($quiz);
    }

    $quizObj = \mod_quiz\quiz_settings::create((int)$quiz->id);
    $calculator = $quizObj->get_grade_calculator();
    $calculator->recompute_quiz_sumgrades();
    $calculator->update_quiz_maximum_grade(100.0);

    $gradeItem = grade_item::fetch([
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'quiz',
        'iteminstance' => $quiz->id,
        'itemnumber' => 0,
    ]);
    if ($gradeItem) {
        $changed = false;
        if ((float)$gradeItem->grademax !== 100.0) {
            $gradeItem->grademax = 100.0;
            $changed = true;
        }
        if ((float)$gradeItem->gradepass !== $passingPct) {
            $gradeItem->gradepass = $passingPct;
            $changed = true;
        }
        if ($changed) {
            $gradeItem->update();
        }
    }

    return $DB->get_record('quiz', ['id' => $quiz->id], '*', MUST_EXIST);
}

/**
 * Idempotentne vytvori nebo aktualizuje mod_offlinequiz (2 skupiny A/B a PDF archy), dle vzoru kurz.php.
 */
function polarita_ensure_offlinequiz(stdClass $course, string $shortname, array $offlineData, array $byCategory): stdClass {
    global $DB;

    $cmIdnumber = "{$shortname}-OFFLINE";
    $existingCm = $DB->get_record('course_modules', ['course' => $course->id, 'idnumber' => $cmIdnumber]);

    if (!$existingCm) {
        $cm = polarita_upsert_module($course, 'offlinequiz', $cmIdnumber, (string)$offlineData['name'], [
            'section' => 2,
            'visible' => 1,
            'groupmode' => NOGROUPS,
            'numgroups' => 2,
            'pdfintro' => '',
            'timeopen' => 0,
            'timeclose' => 0,
            'time' => 0,
            'decimalpoints' => 2,
            'questionsperpage' => 0,
            'shufflequestions' => 0,
            'shuffleanswers' => 0,
            'papergray' => 670,
            'fontsize' => 10,
            'fileformat' => 0,
            'pdffont' => 'freesans',
            'participantsusage' => 1,
        ]);
    } else {
        $cm = get_coursemodule_from_id('offlinequiz', $existingCm->id, $course->id, false, MUST_EXIST);
        $existingQuiz = $DB->get_record('offlinequiz', ['id' => $cm->instance], '*', MUST_EXIST);
        if (!$existingQuiz->docscreated) {
            $cm = polarita_upsert_module($course, 'offlinequiz', $cmIdnumber, (string)$offlineData['name'], [
                'section' => 2,
                'visible' => 1,
                'groupmode' => NOGROUPS,
                'numgroups' => 2,
            ]);
        } elseif ($existingQuiz->name !== (string)$offlineData['name']) {
            $DB->set_field('offlinequiz', 'name', (string)$offlineData['name'], ['id' => $existingQuiz->id]);
            rebuild_course_cache((int)$course->id, true);
        }
    }

    $quiz = $DB->get_record('offlinequiz', ['id' => $cm->instance], '*', MUST_EXIST);
    $quiz->cmid = $cm->id;
    $modulecontext = context_module::instance($cm->id);

    $targetCount = (int)$offlineData['question_count'];
    $selected = polarita_select_questions_balanced($offlineData['categories'], $byCategory, $targetCount);
    $variantA = array_map(static fn(array $item): int => $item['questionid'], $selected);
    $variantB = array_reverse($variantA);

    foreach ([1 => $variantA, 2 => $variantB] as $variant => $questions) {
        $group = offlinequiz_get_group($quiz, $variant);
        $quiz->groupid = $group->id;
        $existingIds = array_map('intval', offlinequiz_get_group_question_ids($quiz, $group->id));
        if (!$existingIds && !$quiz->docscreated) {
            foreach ($questions as $qid) {
                if (!offlinequiz_add_offlinequiz_question($qid, $quiz)) {
                    throw new RuntimeException("Otazku {$qid} nelze priradit do offline varianty {$variant}.");
                }
            }
            offlinequiz_update_sumgrades($quiz, $group->id);
        }
    }

    if (!$quiz->docscreated) {
        foreach ([1, 2] as $variant) {
            $group = offlinequiz_get_group($quiz, $variant);
            $quiz->groupid = $group->id;
            $usage = offlinequiz_get_group_template_usage($quiz, $group, $modulecontext);
            $group->questionfilename = offlinequiz_create_pdf_question($usage, $quiz, $group, $course->id, $modulecontext)->get_filename();
            $group->answerfilename = offlinequiz_create_pdf_answer(
                offlinequiz_get_maxanswers($quiz, [$group]),
                $usage,
                $quiz,
                $group,
                $course->id,
                $modulecontext
            )->get_filename();
            $group->correctionfilename = offlinequiz_create_pdf_question($usage, $quiz, $group, $course->id, $modulecontext, true)->get_filename();
            $DB->update_record('offlinequiz_groups', $group);
        }
        $DB->set_field('offlinequiz', 'id_digits', get_config('offlinequiz', 'ID_digits'), ['id' => $quiz->id]);
        $DB->set_field('offlinequiz', 'docscreated', 1, ['id' => $quiz->id]);
        \mod_offlinequiz\event\docs_created::create([
            'context' => $modulecontext,
            'other' => ['offlinequizid' => $quiz->id, 'reportname' => 'createpdfs', 'doctype' => 'PDF'],
        ])->trigger();
    }

    return $DB->get_record('offlinequiz', ['id' => $quiz->id], '*', MUST_EXIST);
}

/**
 * Idempotentne vytvori nebo aktualizuje mod_customcert s ostrou sablonou Polarita s.r.o. a podminkou ze zkousky.
 */
function polarita_ensure_certificate(stdClass $course, array $courseData, stdClass $quiz): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $passingPct = (float)$courseData['quiz']['passing_grade_pct'];
    $certTitle = (string)$courseData['certificate_title'];

    $quizGradeItemId = (int)$DB->get_field('grade_items', 'id', [
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'quiz',
        'iteminstance' => $quiz->id,
        'itemnumber' => 0,
    ], MUST_EXIST);

    $condition = [
        'op' => '&',
        'c' => [['type' => 'grade', 'id' => $quizGradeItemId, 'min' => $passingPct]],
        'showc' => [true],
    ];

    $cm = polarita_upsert_module($course, 'customcert', "{$shortname}-CERT", $certTitle, [
        'section' => 3,
        'visible' => 1,
        'availabilityconditionsjson' => json_encode($condition, JSON_THROW_ON_ERROR),
        'emailothers' => '',
        'emailstudents' => 0,
        'emailteachers' => 0,
        'issueautomatically' => 0,
    ]);

    if (json_decode($cm->availability ?? 'null', true) != $condition) {
        throw new RuntimeException("Osvedceni {$shortname}-CERT nema nastavenou podminku {$passingPct} % ze zkousky.");
    }

    $cert = $DB->get_record('customcert', ['id' => $cm->instance], '*', MUST_EXIST);
    $pages = (new page_repository())->list_by_template((int)$cert->templateid);
    $page = reset($pages);
    if (!$page) {
        throw new RuntimeException("Sablona customcert {$shortname}-CERT nema stranku.");
    }

    $factory = element_factory::build_with_defaults();
    $elements = new element_repository($factory);

    $layoutRows = [
        ['Vydavatel', 'text', 'Polarita s.r.o. · IČO 14180324', 24, 12],
        ['Název osvědčení', 'text', $certTitle, 42, 20],
        ['Potvrzení', 'text', 'Toto osvědčení potvrzuje, že', 70, 12],
        ['Jméno absolventa', 'studentname', '', 82, 18],
        ['Kurz', 'text', 'úspěšně absolvoval(a) program: ' . (string)$courseData['name'], 102, 13],
        ['Kód programu', 'text', 'Kód programu: ' . $shortname, 124, 11],
        ['Popisek data vydání', 'text', 'Datum vydání:', 142, 11],
        ['Datum vydání', 'date', '', 150, 12],
        ['Popisek ověřovacího kódu', 'text', 'Ověřovací kód osvědčení:', 170, 10],
        ['Ověřovací kód', 'code', '', 177, 10],
        ['Ověření QR kódem', 'qrcode', '', 196, 0],
    ];

    foreach ($layoutRows as [$elName, $elType, $elText, $posY, $fontSize]) {
        $record = (object)[
            'pageid' => $page->id,
            'name' => $elName,
            'element' => $elType,
            'posx' => 20,
            'posy' => $posY,
            'refpoint' => 0,
            'alignment' => 'L',
        ];
        $elementInstance = $factory->create($elType, $record);

        if ($elType === 'qrcode') {
            $form = (object)['width' => 32, 'height' => 32];
        } elseif ($elType === 'date') {
            $dateItem = defined('CUSTOMCERT_DATE_ISSUE') ? CUSTOMCERT_DATE_ISSUE : -1;
            $dateFormat = 'strftimedatefullshort';
            if (class_exists('\mod_customcert\element_helper')
                    && method_exists('\mod_customcert\element_helper', 'get_date_formats')) {
                $formats = \mod_customcert\element_helper::get_date_formats();
                if (is_array($formats) && $formats) {
                    $keys = array_keys($formats);
                    $dateFormat = isset($formats['strftimedatefullshort'])
                        ? 'strftimedatefullshort'
                        : (string)$keys[0];
                }
            }
            $form = (object)[
                'dateitem' => $dateItem,
                'dateformat' => $dateFormat,
                'font' => 'freesans',
                'fontsize' => $fontSize,
                'colour' => '202020',
                'width' => 170,
            ];
        } elseif ($elType === 'code') {
            $form = (object)[
                'font' => 'freesans',
                'fontsize' => $fontSize,
                'colour' => '202020',
                'width' => 170,
            ];
        } else {
            $form = (object)[
                'text' => $elText,
                'font' => 'freesans',
                'fontsize' => $fontSize,
                'colour' => '202020',
                'width' => 170,
            ];
        }

        $record->data = persistence_helper::to_json_data($elementInstance, $form);
        $existingEl = $DB->get_record('customcert_elements', [
            'pageid' => $page->id,
            'name' => $elName,
            'element' => $elType,
        ]);

        if ($existingEl) {
            if ($existingEl->data !== $record->data
                    || (int)$existingEl->posx !== 20
                    || (int)$existingEl->posy !== $posY) {
                $existingEl->data = $record->data;
                $existingEl->posx = 20;
                $existingEl->posy = $posY;
                $DB->update_record('customcert_elements', $existingEl);
            }
            continue;
        }

        $elements->create($elementInstance, element_layout::from_record($record));
    }

    return $cert;
}

$admin = get_complete_user_data('username', 'spravce') ?: get_admin();
if (!$admin || !is_siteadmin($admin)) {
    throw new RuntimeException('Chybi ucet spravce Moodle.');
}
\core\session\manager::set_user($admin);

$categoriesByCode = [];
foreach ($payload['question_categories'] as $cat) {
    $categoriesByCode[(string)$cat['code']] = $cat;
}

polarita_configure_site();

$studentRoleId = (int)$DB->get_field('role', 'id', ['shortname' => 'student'], MUST_EXIST);

$summary = [
    'courses_created_or_updated' => 0,
    'lessons_count' => 0,
    'questions_imported' => 0,
    'quizzes_ready' => 0,
    'offlinequizzes_ready' => 0,
    'certs_ready' => 0,
];

foreach ($payload['courses'] as $courseData) {
    $shortname = (string)$courseData['code'];

    $transaction = $DB->start_delegated_transaction();
    $course = polarita_ensure_course($courseData);
    $PAGE = new \moodle_page();
    $GLOBALS['PAGE'] = $PAGE;
    $PAGE->set_course($course);

    polarita_ensure_enrolments($course, (string)$courseData['enrol_key'], $studentRoleId);

    $bankCm = polarita_ensure_qbank($course, "{$shortname}-QBANK", "Banka otázek — {$shortname}");
    $neededCategories = array_values(array_unique(array_merge(
        $courseData['quiz']['categories'] ?? [],
        $courseData['offline_quiz']['categories'] ?? []
    )));

    $qResult = polarita_import_questions($bankCm, $neededCategories, $categoriesByCode);
    $summary['questions_imported'] += $qResult['imported'];

    $summary['lessons_count'] += polarita_ensure_lessons($course, $shortname, $courseData['modules'] ?? []);

    $quiz = polarita_ensure_quiz($course, $courseData, $qResult['by_category']);
    $summary['quizzes_ready']++;

    polarita_ensure_certificate($course, $courseData, $quiz);
    $summary['certs_ready']++;

    $transaction->allow_commit();

    if (!empty($courseData['offline_quiz'])) {
        $offlineTx = $DB->start_delegated_transaction();
        polarita_ensure_offlinequiz($course, $shortname, $courseData['offline_quiz'], $qResult['by_category']);
        $offlineTx->allow_commit();
        $summary['offlinequizzes_ready']++;
    }

    rebuild_course_cache((int)$course->id, true);
    $summary['courses_created_or_updated']++;
}

echo json_encode($summary, JSON_UNESCAPED_UNICODE | JSON_PRETTY_PRINT | JSON_THROW_ON_ERROR) . "\n";

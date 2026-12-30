<?php
declare(strict_types=1);

session_start();
require_once __DIR__ . '/../libs/db.php';
require_once __DIR__ . '/includes/datatables.php';
require_once __DIR__ . '/../libs/etiquetas.php';
require_once __DIR__ . '/../libs/fechas.php';
require_once __DIR__ . '/../libs/alarmas.php';
require_once __DIR__ . '/../libs/rutas.php';
require_once __DIR__ . '/../libs/rutas_sesiones.php';
require_once __DIR__ . '/../libs/fotos.php';
require_once __DIR__ . '/../libs/accesos.php';
require_once __DIR__ . '/../libs/avistamientos.php';
require_once __DIR__ . '/../libs/face_thumb.php';
require_once __DIR__ . '/includes/terminos.php';

$videos_habilitados = function_exists('videos_habilitados') && videos_habilitados();

header('Content-Type: application/json; charset=UTF-8');
$table = (string)($_GET['table'] ?? '');
$request = datatables_request($_GET);

function dt_json(array $request, int $total, int $filtered, array $data, ?string $error = null): never
{
    $response = datatables_response($request['draw'], $total, $filtered, $data);
    if ($error !== null) {
        $response['error'] = $error;
    }
    echo datatables_encode($response);
    exit;
}

if (empty($_SESSION['user']) || empty($_SESSION['local_id'])) {
    http_response_code(401);
    dt_json($request, 0, 0, [], 'No autorizado');
}

$local = (int)$_SESSION['local_id'];
$esc = static fn($v): string => datatables_html((string)$v);
$like = trim((string)($_GET['search']['value'] ?? ''));
$offset = $request['start']; $limit = $request['length'];

try {
if ($table === 'visitantes') {
    // Personas: una persona existe porque se le ha identificado un rostro.
    // No hay filtro "sin rostro" aquí; el listado agrupa estancias por persona.
    $where = ['e.camara_id IN (SELECT id FROM camaras WHERE local_id = ?)']; $params = [$local];
    $from = 'estancias e JOIN personas p ON p.id=e.persona_id';
    if (!empty($_GET['camara']) && $_GET['camara'] !== '-') { $where[]='e.camara_id=?'; $params[]=(int)$_GET['camara']; }
    if ((string)($_GET['trabajador'] ?? '') === '1') $where[]='p.trabajador=1';
    // Rango por defecto: hoy completo (00:00 → 23:59) si el filtro no llega.
    [$fdesde, $fhasta] = rango_fechas_a_sql(trim((string)($_GET['desde'] ?? '')), trim((string)($_GET['hasta'] ?? '')), date('Y-m-d 00:00:00'), date('Y-m-d 23:59:59'));
    $where[]='e.fecha_ini>=?'; $params[]=$fdesde;
    $where[]='e.fecha_ini<=?'; $params[]=$fhasta;
    if ($like !== '') { $where[]='(p.nombre LIKE ? OR p.cod_interno LIKE ?)'; $params[]="%$like%"; $params[]="%$like%"; }
    $w=implode(' AND ',$where);
    $total=(int)(DB::selectOne('SELECT COUNT(DISTINCT e.persona_id) n FROM '.$from.' WHERE e.camara_id IN (SELECT id FROM camaras WHERE local_id=?)',[$local])['n']??0);
    $filtered=(int)(DB::selectOne('SELECT COUNT(DISTINCT e.persona_id) n FROM '.$from.' WHERE '.$w,$params)['n']??0);
    $order=datatables_order($request['column'], ['0'=>'MAX(e.fecha_ini)','1'=>'p.nombre','2'=>'MAX(e.fecha_ini)','3'=>'COUNT(e.id)']);
    $rows=DB::select('SELECT e.persona_id,p.cod_interno,p.nombre,p.trabajador,MAX(e.fecha_ini) ultima,COUNT(e.id) estancias FROM '.$from.' WHERE '.$w.' GROUP BY e.persona_id,p.cod_interno,p.nombre,p.trabajador ORDER BY '.$order.' '.$request['direction'].' LIMIT '.$limit.' OFFSET '.$offset,$params);
    // Foto de cada persona: la más reciente DENTRO de los filtros del listado
    // (mismo rango de fechas y misma cámara). Si no hay ninguna dentro, la
    // celda se queda vacía («—»): no se muestra una foto de fuera del filtro.
    $camara_foto = (!empty($_GET['camara']) && $_GET['camara'] !== '-') ? (int)$_GET['camara'] : 0;
    $filtros_foto = ['local_id' => $local, 'camara_id' => $camara_foto, 'desde' => $fdesde, 'hasta' => $fhasta];
    $data=[];
    foreach ($rows as $r) {
        $id=(int)$r['persona_id']; $name=$r['nombre']!==''?$r['nombre']:$r['cod_interno'];
        $label_p = persona_label($name, $r['cod_interno']);
        $foto_id = foto_persona_reciente_id($id, $filtros_foto, false);
        $thumb_url = $foto_id > 0 ? './caras_procesadas/' . $foto_id . '.jpg' : '';
        $acciones='<a href="?page=visitantes&mode=editar&id='.$id.'">Ver</a> · <a href="?page=accesos&persona_id='.$id.'">'.htmlspecialchars(rf_term("nav-accesos"),ENT_QUOTES).'</a>'.($videos_habilitados?' · <a href="?page=visitantes&mode=editar&id='.$id.'#videos">Vídeos</a>':'').' · <a href="?page=lineas&persona_id='.$id.'">Cruces</a> · <a href="?page=rutas&persona_id='.$id.'">Rutas</a>';if((int)$r['trabajador']===1)$acciones.=' · <a href="?page=fichajes&persona_id='.$id.'">Fichajes</a>';
        $acciones.=' · <a href="javascript:;" class="rf-im-unir" data-id="'.$id.'" data-label="'.$esc($label_p).'" data-cod="'.$esc($r['cod_interno']).'" data-thumb="'.$esc($thumb_url).'" title="Unir esta persona con otra (fusionar identidades)">Unir</a>';
        $celda_foto='<span class="rf-im-celda-foto"><input type="checkbox" class="rf-im-sel" data-id="'.$id.'" data-label="'.$esc($label_p).'" data-cod="'.$esc($r['cod_interno']).'" data-thumb="'.$esc($thumb_url).'" aria-label="Seleccionar para unir"></span> ';
        $celda_foto.=$thumb_url!==''?'<span class="inline-block">'.rf_face_thumb($foto_id,'','Foto de '.$name,'rf-face-thumb--xs').'</span>':'<span class="text-xs text-gray-500">—</span>';
        $data[]=[
        $celda_foto,
        '<a class="text-theme-1 font-medium hover:underline" href="?page=visitantes&mode=editar&id='.$id.'">'.$esc($label_p).'</a>',
        $esc($r['ultima']), (int)$r['estancias'], $acciones]; }
    dt_json($request,$total,$filtered,$data);
}

if ($table === 'accesos') {
    // Presencias: "" = solo identificadas (defecto), "todos", "1" = solo sin identificar.
    $modo = (string)($_GET['sin_rostro'] ?? '');
    if (!in_array($modo, ['1', 'todos'], true)) { $modo = ''; }
    $verSin = ($modo === '1' || $modo === 'todos');
    $soloSin = ($modo === '1');
    [$fdesde, $fhasta] = rango_fechas_a_sql((string)($_GET['desde'] ?? ''), (string)($_GET['hasta'] ?? ''), date('Y-m-d H:i:s', time() - 86400), date('Y-m-d H:i:s'));
    $where=['e.fecha_ini>=?','e.fecha_ini<=?']; $params=[$fdesde,$fhasta];
    $cam_filtro = (!empty($_GET['camara']) && $_GET['camara'] !== '-');
    if ($cam_filtro) { $where[]='e.camara_id=?'; $params[]=(int)$_GET['camara']; } else { $where[]='c.local_id=?'; $params[]=$local; }
    $persona_filtro = (!empty($_GET['persona_id']) && $_GET['persona_id'] !== '-');
    if ($persona_filtro) { $where[]='e.persona_id=?'; $params[]=(int)$_GET['persona_id']; }
    if($like!==''){ $where[]='(p.nombre LIKE ? OR p.cod_interno LIKE ?)';$params[]="%$like%";$params[]="%$like%"; }
    $w=implode(' AND ',$where); $base='estancias e JOIN personas p ON p.id=e.persona_id JOIN camaras c ON c.id=e.camara_id';
    $total=0; $filtered=0; $rows=[];
    if (!$soloSin) {
        $total=(int)(DB::selectOne('SELECT COUNT(*) n FROM '.$base.' WHERE e.fecha_ini>=? AND e.fecha_ini<=? AND c.local_id=?',[$params[0],$params[1],$local])['n']??0);
        $filtered=(int)(DB::selectOne('SELECT COUNT(*) n FROM '.$base.' WHERE '.$w,$params)['n']??0);
        $rows=DB::select('SELECT e.id,e.persona_id,e.fecha_ini,e.fecha_fin,p.nombre,p.cod_interno,c.id camara_id,c.descripcion camara,(SELECT MIN(v.id) FROM videos v WHERE v.local_id=c.local_id AND v.camara_id=e.camara_id AND v.fecha_ini<=e.fecha_fin AND COALESCE(v.fecha_fin,v.fecha_ini)>=e.fecha_ini) video_id FROM '.$base.' WHERE '.$w.' ORDER BY e.fecha_ini '.$request['direction'].' LIMIT '.($verSin ? 2000 : $limit).' OFFSET '.($verSin ? 0 : $offset),$params);
    }
    $sinRows = [];
    if ($verSin) {
        // Los avistamientos sin_rostro no tienen persona: no salen al filtrar
        // por persona ni al buscar por nombre.
        if (!$persona_filtro && $like === '') {
            $sw = ['a.local_id = ?', "a.estado = 'sin_rostro'", 'a.ts_ini IS NOT NULL', 'a.ts_ini >= ?', 'a.ts_ini <= ?'];
            $sp = [$local, $fdesde, $fhasta];
            if ($cam_filtro) { $sw[] = 'a.camara_id = ?'; $sp[] = (string)(int)$_GET['camara']; }
            $sinTotal = (int)(DB::selectOne("SELECT COUNT(*) n FROM avistamientos a WHERE ".implode(' AND ',$sw), $sp)['n'] ?? 0);
            if ($soloSin) {
                $total = $sinTotal; $filtered = $sinTotal;
                $sinRows = DB::select("SELECT a.id,a.camara_id,a.ts_ini,a.ts_fin,a.metodo,a.calidad,(SELECT f.id FROM fotos f WHERE f.avistamiento_id = a.id ORDER BY f.id ASC LIMIT 1) foto_id FROM avistamientos a WHERE ".implode(' AND ',$sw).' ORDER BY a.ts_ini '.$request['direction'].' LIMIT '.$limit.' OFFSET '.$offset, $sp);
            } else {
                $sinRows = DB::select("SELECT a.id,a.camara_id,a.ts_ini,a.ts_fin,a.metodo,a.calidad,(SELECT f.id FROM fotos f WHERE f.avistamiento_id = a.id ORDER BY f.id ASC LIMIT 1) foto_id FROM avistamientos a WHERE ".implode(' AND ',$sw).' ORDER BY a.ts_ini '.$request['direction'].' LIMIT 2000',$sp);
                $total += $sinTotal;
                $filtered += count($sinRows);
            }
        }
    }
    $camaras_por_id = [];
    if ($verSin) {
        foreach (DB::select('SELECT id, descripcion FROM camaras WHERE local_id = ?', [$local]) as $c) {
            $camaras_por_id[(int)$c['id']] = (string)$c['descripcion'];
        }
    }
    $items = [];
    if (!$soloSin) {
        foreach ($rows as $r) { $items[] = ['ts' => (int)strtotime((string)$r['fecha_ini']), 'estancia' => $r]; }
    }
    foreach ($sinRows as $s) { $items[] = ['ts' => (int)strtotime((string)$s['ts_ini']), 'sin_rostro' => $s]; }
    if ($verSin && !$soloSin) {
        usort($items, static function ($a, $b) use ($request) {
            return $request['direction'] === 'ASC' ? ($a['ts'] <=> $b['ts']) : ($b['ts'] <=> $a['ts']);
        });
        $items = array_slice($items, $offset, $limit);
    }
    $ids=[]; foreach($items as $it){ if(isset($it['estancia'])){ $ids[]=(int)$it['estancia']['id']; } }
    $fotos=[];$calidad=[];if($ids){$in=implode(',',array_fill(0,count($ids),'?'));foreach(DB::select('SELECT estancia_id,GROUP_CONCAT(id ORDER BY id) ids,MAX(quality_label) calidad FROM fotos WHERE estancia_id IN ('.$in.') GROUP BY estancia_id',$ids) as $f){$fotos[(int)$f['estancia_id']]=array_map('intval',array_filter(explode(',',(string)$f['ids'])));$calidad[(int)$f['estancia_id']]=(string)($f['calidad']??'');}}
    $data=[];
    $render_sin = static function ($s) use ($camaras_por_id, $esc, $local, $videos_habilitados) {
        $sid = (int)($s['id'] ?? 0);
        $fid = (int)($s['foto_id'] ?? 0);
        $furl = $fid > 0 ? foto_url($fid) : '';
        $foto = $fid > 0 ? rf_face_thumb($fid, '', 'Evidencia sin identificar', 'rf-face-thumb--xs') : '<span class="text-xs text-gray-500">—</span>';
        $cam_id = (int)$s['camara_id'];
        $cam_lbl = $camaras_por_id[$cam_id] ?? ('cam_' . $cam_id);
        $motivo = avist_motivo_legible($local, $sid, (string)($s['metodo'] ?? ''));
        $origen = avist_origen_legible($local, $sid);
        $sub = '<span class="block text-xs text-gray-500 dark:text-gray-600">'.$esc($motivo).'</span>';
        if ($origen !== '') {
            $sub .= '<span class="rf-badge rf-badge--muted">'.$esc($origen).'</span>';
        }
        $ap = avist_apariencia_legible($local, $sid);
        if ($ap !== '') {
            $sub .= '<span class="block text-xs text-gray-500 dark:text-gray-600">'.$esc($ap).'</span>';
        }
        $acc = $furl !== ''
            ? '<a class="text-theme-1 font-medium hover:underline" href="javascript:;" onclick="verFoto('.datatables_html((string)json_encode($furl, JSON_UNESCAPED_SLASHES)).',\'Presencia sin identificar\')">Ver foto</a>'
            : '<span class="text-xs text-gray-500">—</span>';
        return [
            $esc($s['ts_ini']),
            '—',
            '<span class="rf-badge rf-badge--muted">Sin identificar</span>'.$sub,
            camara_link($cam_id, $cam_lbl),
            $foto,
            ...($videos_habilitados ? ['<span class="text-xs text-gray-500">—</span>'] : []),
            '<span class="text-xs text-gray-500">—</span>',
            $acc
        ];
    };
    foreach($items as $it){
        if (isset($it['sin_rostro'])) { $data[] = $render_sin($it['sin_rostro']); continue; }
        $r = $it['estancia'] ?? $it;
        $id=(int)$r['persona_id'];$n=$r['nombre']?:$r['cod_interno'];$fh='';$n_pub=0;foreach(($fotos[(int)$r['id']]??[]) as $fid){if($n_pub>=2){break;}$thumb=rf_face_thumb((int)$fid,'','Foto de '.$n,'rf-face-thumb--xs');if($thumb===''){continue;}$fh.='<span class="inline-block mr-1 align-middle">'.$thumb.'</span>';$n_pub++;}if($fh===''){$fh='<span class="text-xs text-gray-500">—</span>';}$cal=(string)($calidad[(int)$r['id']]??'');if($cal!==''){$fh.='<div class="text-xs text-gray-500 dark:text-gray-600 mt-1">Calidad: <b>'.$esc($cal).'</b></div>';}$abierta=estancia_abierta($r['fecha_fin']);$ultima=$abierta?'<span class="rf-badge rf-badge--open">Abierta</span>':$esc($r['fecha_fin']);$dur=$abierta?'<span class="text-xs text-gray-500">en curso</span>':$esc(formato_duracion(max(1,strtotime((string)$r['fecha_fin'])-strtotime((string)$r['fecha_ini']))));$cod=((string)($r['cod_interno']??'')!=='')?'<span class="block text-xs text-gray-500 dark:text-gray-600">'.$esc($r['cod_interno']).'</span>':'';$video=$r['video_id']?'<a href="../video.php?id='.(int)$r['video_id'].'" target="_blank">▶ Ver</a>':'<span class="text-xs text-gray-500">—</span>';$acciones='<a class="text-theme-1 font-medium hover:underline" href="?page=visitantes&mode=editar&id='.$id.'">Ver</a> · <a class="hover:underline" href="?page=lineas&persona_id='.$id.'">Cruces</a> · <a class="hover:underline" href="?page=rutas&estancia_id='.(int)$r['id'].'">Ruta</a>';$data[]=[ $esc($r['fecha_ini']),$ultima,'<a class="text-theme-1 font-medium hover:underline" href="?page=visitantes&mode=editar&id='.$id.'">'.$esc($n).'</a>'.$cod,camara_link((int)$r['camara_id'],$r['camara']),$fh,...($videos_habilitados?[$video]:[]),$dur,$acciones];}
    dt_json($request,$total,$filtered,$data);
}

if ($table === 'fichajes') {
    [$fi_desde, $fi_hasta] = rango_fechas_a_sql(trim((string)($_GET['desde']??'')), trim((string)($_GET['hasta']??'')), date('Y-m-d 00:00:00'), date('Y-m-d 23:59:59'));
    $where=['f.local_id=?','f.fecha>=?','f.fecha<=?'];$params=[$local,$fi_desde,$fi_hasta];if(!empty($_GET['persona_id'])&&$_GET['persona_id']!=='-'){$where[]='f.persona_id=?';$params[]=(int)$_GET['persona_id'];}$w=implode(' AND ',$where);$total=(int)(DB::selectOne('SELECT COUNT(*) n FROM fichajes f WHERE f.local_id=?',[$local])['n']??0);$filtered=(int)(DB::selectOne('SELECT COUNT(*) n FROM fichajes f JOIN personas p ON p.id=f.persona_id WHERE '.$w,$params)['n']??0);$rows=DB::select('SELECT f.*,p.nombre,p.cod_interno,ce.descripcion cam_entrada,cs.descripcion cam_salida FROM fichajes f JOIN personas p ON p.id=f.persona_id LEFT JOIN camaras ce ON ce.id=f.entrada_camara_id LEFT JOIN camaras cs ON cs.id=f.salida_camara_id WHERE '.$w.' ORDER BY f.fecha DESC,p.nombre,f.bloque LIMIT '.$limit.' OFFSET '.$offset,$params);$data=[];foreach($rows as $r){$entE=(int)($r['entrada_estancia_id']??0);$entC=(int)($r['entrada_cruce_id']??0);$fidE=$entE>0?foto_estancia_primera_id($entE):($entC>0?accesos_foto_cruce_id($entC):0);$cellE=$fidE>0?rf_face_thumb($fidE,'Entrada','Foto de entrada','rf-face-thumb--xs'):'<span class="text-xs text-gray-500">—</span>';$salE=(int)($r['salida_estancia_id']??0);$salC=(int)($r['salida_cruce_id']??0);$fidS=$salE>0?foto_estancia_primera_id($salE,true):($salC>0?accesos_foto_cruce_id($salC):0);$cellS=$fidS>0?rf_face_thumb($fidS,'Salida','Foto de salida','rf-face-thumb--xs'):'<span class="text-xs text-gray-500">—</span>';$dur='—';if(!empty($r['entrada_hora'])&&!empty($r['salida_hora'])){$dur=$esc(formato_duracion(max(1,strtotime($r['salida_hora'])-strtotime($r['entrada_hora']))));}$data[]=[persona_link((int)$r['persona_id'],persona_label($r['nombre'],$r['cod_interno'])),$esc($r['fecha']),(int)$r['bloque'],$esc($r['entrada_hora']??'—'),$r['entrada_camara_id']?camara_link((int)$r['entrada_camara_id'],$r['cam_entrada']):'—',$cellE,$esc($r['salida_hora']??'—'),$r['salida_camara_id']?camara_link((int)$r['salida_camara_id'],$r['cam_salida']):'—',$cellS,$dur,$esc($r['estado'])];}dt_json($request,$total,$filtered,$data);
}

if ($table === 'lineas') {
    // Persona efectiva: manual bloqueada manda; si no, la identidad actual del
    // avistamiento (si está asociado) y, si no, la caché de `persona_id`.
    $pexpr = 'CASE WHEN cl.asociacion_bloqueada = 1 THEN cl.persona_id ELSE COALESCE(av.persona_id, cl.persona_id) END';
    [$l_desde, $l_hasta] = rango_fechas_a_sql(trim((string)($_GET['desde'] ?? '')), trim((string)($_GET['hasta'] ?? '')), date('Y-m-d 00:00:00'), date('Y-m-d 23:59:59'));
    $where = ['c.local_id=?', 'cl.fecha>=?', 'cl.fecha<=?'];
    $params = [$local, $l_desde, $l_hasta];
    foreach ([['camara', 'c.id'], ['linea', 'cl.linea_id'], ['trayectoria', 'cl.direccion']] as $f) {
        if (!empty($_GET[$f[0]]) && $_GET[$f[0]] !== '-') { $where[] = $f[1] . '=?'; $params[] = (int)$_GET[$f[0]]; }
    }
    if (!empty($_GET['persona_id']) && $_GET['persona_id'] !== '-') {
        $where[] = '(' . $pexpr . ') = ?'; $params[] = (int)$_GET['persona_id'];
    }
    if (!empty($_GET['estado']) && $_GET['estado'] !== '-') {
        $estado_f = (string)$_GET['estado'];
        if ($estado_f === 'identificadas') {
            $where[] = "cl.estado_asociacion IN ('identificado_auto','identificado_manual')";
        } elseif ($estado_f === 'sin_identificar') {
            $where[] = "cl.estado_asociacion IN ('no_identificado','no_identificado_manual','ambiguo','pendiente','legacy_sin_verificar')";
        } elseif (in_array($estado_f, ['pendiente','identificado_auto','no_identificado','ambiguo','identificado_manual','no_identificado_manual','legacy_sin_verificar'], true)) {
            $where[] = 'cl.estado_asociacion = ?'; $params[] = $estado_f;
        }
    }
    $w = implode(' AND ', $where);
    // Personas del local para la corrección manual inline de cada cruce.
    $personas_local = DB::select(
        "SELECT id, cod_interno, nombre FROM personas
          WHERE local_id = ? AND (estado IS NULL OR estado <> 'fusionada')
          ORDER BY nombre ASC, cod_interno ASC",
        [$local]
    );
    $opts_personas = '<option value="">Automático</option><option value="0">No identificada</option>';
    foreach ($personas_local as $p) {
        $pl = (string)$p["nombre"] !== "" ? (string)$p["nombre"] : (string)$p["cod_interno"];
        $opts_personas .= '<option value="' . (int)$p["id"] . '">' . $esc($pl) . '</option>';
    }
    $base = 'cruces_lineas cl'
        . ' LEFT JOIN lineas l ON l.id=cl.linea_id'
        . ' LEFT JOIN camaras c ON c.id=l.camara_id'
        . ' LEFT JOIN avistamientos av ON av.id=cl.avistamiento_id'
        . ' LEFT JOIN personas p ON p.id=' . $pexpr;
    $total = (int)(DB::selectOne('SELECT COUNT(*) n FROM ' . $base . ' WHERE c.local_id=?', [$local])['n'] ?? 0);
    $filtered = (int)(DB::selectOne('SELECT COUNT(*) n FROM ' . $base . ' WHERE ' . $w, $params)['n'] ?? 0);
    $rows = DB::select('SELECT cl.*,l.nombre linea_nombre,c.id camara_id,c.descripcion camara,'
        . 'p.nombre persona_nombre,p.cod_interno,p.estado AS persona_estado,'
        . $pexpr . ' AS persona_efectiva FROM ' . $base . ' WHERE ' . $w
        . ' ORDER BY cl.created DESC LIMIT ' . $limit . ' OFFSET ' . $offset, $params);
    $data = [];
    foreach ($rows as $r) {
        $fu = '../motor/fotos_lineas/' . (int)$r['linea_id'] . '/' . (string)$r['identificador'] . '.jpg';
        $fu_js = htmlspecialchars((string)json_encode($fu, JSON_UNESCAPED_SLASHES), ENT_QUOTES, 'UTF-8');
        $foto = $fu !== '' ? '<img alt="Foto del cruce" onclick="verFoto(' . $fu_js . ',\'Cruce\')" onerror="this.style.display=\'none\'" class="img-thumb cursor-pointer" src="' . $esc($fu) . '">' : '—';
        $estado = (string)($r['estado_asociacion'] ?? 'pendiente');
        $pid = (int)($r['persona_efectiva'] ?? 0);
        $nombre = (string)($r['persona_nombre'] ?? '') !== '' ? (string)$r['persona_nombre'] : (string)($r['cod_interno'] ?? '');
        $badge = static function (string $texto, string $clase): string {
            return '<span class="rf-badge ' . $clase . ' text-xs">' . htmlspecialchars($texto, ENT_QUOTES) . '</span>';
        };
        if ($pid > 0 && in_array($estado, ['identificado_auto', 'legacy_sin_verificar', 'identificado_manual'], true)) {
            $celda = persona_link($pid, persona_label($nombre, $r['cod_interno']));
            $celda .= ' ' . ($estado === 'identificado_manual'
                ? $badge('Manual', 'rf-badge--manual')
                : ($estado === 'legacy_sin_verificar' ? $badge('Sin verificar', 'rf-badge--warn') : $badge('Auto', 'rf-badge--auto')));
        } elseif ($estado === 'ambiguo') {
            $celda = $badge('Asociación ambigua', 'rf-badge--warn');
        } elseif ($estado === 'pendiente') {
            $celda = $badge('Pendiente', 'rf-badge--muted');
        } elseif ($estado === 'no_identificado_manual') {
            $celda = $badge('No identificada (manual)', 'rf-badge--muted');
        } else {
            $celda = $badge('No identificada', 'rf-badge--muted');
        }
        $data[] = [
            $esc($r['fecha']),
            camara_link((int)$r['camara_id'], $r['camara']),
            $esc($r['linea_nombre']),
            ((int)$r['direccion'] === 1 ? '← ' : '→ ') . ((int)$r['direccion'] === 1 ? 'Derecha a Izquierda' : 'Izquierda a Derecha'),
            $celda,
            ...($videos_habilitados ? [$r['video_id'] ? '<a class="text-theme-1 font-medium hover:underline" href="../video.php?id=' . (int)$r['video_id'] . '" target="_blank">▶ Ver</a>' : '—'] : []),
            $foto,
            '<select class="input border text-xs" title="Corregir la persona de este cruce" onchange="rfCruceManual(' . (int)$r['id'] . ',this.value,this)">'
                . $opts_personas . '</select>'
        ];
    }
    dt_json($request, $total, $filtered, $data);
}

if ($table === 'locales') {
    $where='1=1';$params=[];if($like!==''){$where='(nombre LIKE ? OR url_logo LIKE ?)';$params=["%$like%","%$like%"];} $total=(int)(DB::selectOne('SELECT COUNT(*) n FROM locales')['n']??0);$filtered=(int)(DB::selectOne('SELECT COUNT(*) n FROM locales WHERE '.$where,$params)['n']??0);$rows=DB::select('SELECT l.*, (SELECT COUNT(*) FROM camaras c WHERE c.local_id=l.id) camaras,(SELECT COUNT(*) FROM personas p WHERE p.local_id=l.id) personas FROM locales l WHERE '.$where.' ORDER BY l.id '.$request['direction'].' LIMIT '.$limit.' OFFSET '.$offset,$params);$data=[];foreach($rows as $r){$data[]=['<span class="rf-local-logo"><img alt="Logo de '.$esc($r['nombre']).'" loading="lazy" src="'.$esc($r['url_logo']).'" onerror="this.style.display=\'none\';this.parentNode.classList.add(\'rf-local-logo--empty\')"></span>',$esc($r['nombre']),(int)$r['aforo_max'],(int)$r['aforo_actual'],(int)$r['camaras'],(int)$r['personas'],'<a class="text-theme-1 font-medium hover:underline" href="?page=locales&mode=editar&id='.(int)$r['id'].'">Editar</a>'];}dt_json($request,$total,$filtered,$data);
}

if ($table === 'alarmas' || $table === 'alarmas_telefonos' || $table === 'config_locales') {
    if ($table === 'alarmas_telefonos') {
        $total=(int)(DB::selectOne('SELECT COUNT(*) n FROM alarmas_telefonos WHERE local_id=?',[$local])['n']??0);
        $rows=DB::select('SELECT id,nombre,telefono,activo FROM alarmas_telefonos WHERE local_id=? ORDER BY id '.$request['direction'].' LIMIT '.$limit.' OFFSET '.$offset,[$local]);$data=[];foreach($rows as $r){$data[]=[$esc($r['nombre']),$esc($r['telefono']),((int)$r['activo']===1?'Activo':'Inactivo'),'<a href="acciones_ajax.php?a=2&id='.(int)$r['id'].'">Quitar</a>'];}dt_json($request,$total,$total,$data);
    }
    if ($table === 'config_locales') {
        $total=(int)(DB::selectOne('SELECT COUNT(*) n FROM locales')['n']??0);$rows=DB::select('SELECT l.*, (SELECT COUNT(*) FROM camaras c WHERE c.local_id=l.id) camaras,(SELECT COUNT(*) FROM personas p WHERE p.local_id=l.id) personas FROM locales l ORDER BY l.id '.$request['direction'].' LIMIT '.$limit.' OFFSET '.$offset);$data=[];foreach($rows as $r){$data[]=['<span class="rf-local-logo"><img alt="Logo de '.$esc($r['nombre']).'" loading="lazy" src="'.$esc($r['url_logo']).'" onerror="this.style.display=\'none\';this.parentNode.classList.add(\'rf-local-logo--empty\')"></span>',$esc($r['nombre']),(int)$r['aforo_max'],(int)$r['aforo_actual'],(int)$r['camaras'],(int)$r['personas'],'<span class="rf-row-actions"><a class="text-theme-1 font-medium hover:underline" href="?page=config&tab=locales&sub=editar&id='.(int)$r['id'].'">Editar</a><span aria-hidden="true">·</span><a class="text-theme-1 font-medium hover:underline" href="javascript:;" onclick="puertasAbrir('.(int)$r['id'].')">Editar puertas</a></span>'];}dt_json($request,$total,$total,$data);
    }
    $total=(int)(DB::selectOne('SELECT COUNT(*) n FROM alarmas WHERE local_id=?',[$local])['n']??0);$rows=DB::select('SELECT a.fecha,a.severidad,a.video_id,a.notificacion_vista,c.id camara_id,c.descripcion camara FROM alarmas a LEFT JOIN camaras c ON c.id=a.camara_id WHERE a.local_id=? ORDER BY a.fecha '.$request['direction'].' LIMIT '.$limit.' OFFSET '.$offset,[$local]);$data=[];foreach($rows as $r){$data[]=[$esc($r['fecha']),$r['camara_id']?camara_link((int)$r['camara_id'],$r['camara']):'Local (cualquier cámara)',$esc(strtoupper($r['severidad'])),...($videos_habilitados?[$r['video_id']?'▶ Ver':'—']:[]),((int)$r['notificacion_vista']===0?'NUEVA':'Vista')];}dt_json($request,$total,$total,$data);
}

if ($table === 'rutas') {
    // Rutas = sesiones de actividad (libs/rutas_sesiones.php). Se procesa antes
    // la cola de recálculo del local para que el índice no esté obsoleto.
    try {
        rutas_procesar_pendientes($local, 50);
    } catch (Throwable $e) {
        error_log('rutas: procesar pendientes local ' . $local . ': ' . $e->getMessage());
    }
    $filtros = [];
    if (!empty($_GET['persona_id']) && $_GET['persona_id'] !== '-') {
        $filtros['persona_id'] = (int)$_GET['persona_id'];
    }
    if (!empty($_GET['camara_id']) && $_GET['camara_id'] !== '-') {
        $filtros['camara_id'] = (int)$_GET['camara_id'];
    }
    $estado_f = (string)($_GET['estado'] ?? '');
    if ($estado_f === 'en_curso' || $estado_f === 'cerrada') {
        $filtros['estado'] = $estado_f;
    }
    $duracion_min = (int)($_GET['duracion_min'] ?? 0);
    if ($duracion_min > 0) {
        // La UI pide minutos; el núcleo filtra `duracion_min` en segundos.
        $filtros['duracion_min'] = $duracion_min * 60;
    }
    $con_cruces = (string)($_GET['con_cruces'] ?? '');
    if ($con_cruces === '1' || $con_cruces === '0') {
        $filtros['con_cruces'] = $con_cruces;
    }
    $texto_rutas = trim((string)($_GET['buscador'] ?? ''));
    if ($texto_rutas === '' && $like !== '') {
        $texto_rutas = $like;
    }
    if ($texto_rutas !== '') {
        $filtros['texto'] = $texto_rutas;
    }
    [$ru_desde, $ru_hasta] = rango_fechas_a_sql(trim((string)($_GET['desde'] ?? '')), trim((string)($_GET['hasta'] ?? '')), date('Y-m-d 00:00:00'), date('Y-m-d 23:59:59'));
    $filtros['desde'] = $ru_desde;
    $filtros['hasta'] = $ru_hasta;

    $total = rutas_contar($local, []);
    $filtered = rutas_contar($local, $filtros);
    $filas = rutas_listar($local, $filtros, $limit, $offset);
    $render_pase = static function (array $r, string $clave_foto, string $clave_fecha, string $titulo) use ($esc): string {
        $foto = $r[$clave_foto] ?? null;
        if (!is_array($foto) || (string)($foto['url'] ?? '') === '') {
            return $esc((string)($r[$clave_fecha] ?? ''));
        }
        $fecha = (string)($foto['captured_at'] ?? $foto['instante'] ?? ($r[$clave_fecha] ?? ''));
        $cam = (string)($foto['camara_nombre'] ?? '');
        $fid = isset($foto['id']) && $foto['id'] !== null ? (int)$foto['id'] : 0;
        if ($fid > 0) {
            $thumb = rf_face_thumb($fid, $fecha, $titulo, 'rf-face-thumb--xs');
            if ($thumb === '') {
                $thumb = '<span class="text-xs text-gray-500">—</span>';
            }
        } else {
            $url = (string)$foto['url'];
            $url_js = htmlspecialchars((string)json_encode($url, JSON_UNESCAPED_SLASHES), ENT_QUOTES, 'UTF-8');
            $titulo_js = htmlspecialchars((string)json_encode($titulo, JSON_UNESCAPED_UNICODE), ENT_QUOTES, 'UTF-8');
            $thumb = '<img alt="' . $esc($titulo) . '" onclick="verFoto(' . $url_js . ',' . $titulo_js . ')" onerror="this.style.display=\'none\'" class="img-thumb cursor-pointer rutas-pase__img" src="' . $esc($url) . '">';
        }
        return '<span class="rutas-pase">'
            . '<span class="rutas-pase__thumb">' . $thumb . '</span>'
            . '<span class="rutas-pase__info">'
            . '<span class="rutas-pase__fecha">' . $esc($fecha) . '</span>'
            . ($cam !== '' ? '<span class="rutas-pase__cam">' . $esc($cam) . '</span>' : '')
            . '</span></span>';
    };
    $data = [];
    foreach ($filas as $r) {
        $estado = ((string)$r['estado'] === 'en_curso')
            ? '<span class="rf-badge rf-badge--open">En curso</span>'
            : '<span class="rf-badge rf-badge--muted">Cerrada</span>';
        $acciones = '<a class="text-theme-1 font-medium hover:underline" href="javascript:;" onclick="abrirRuta(' . (int)$r['id'] . ')">Ver ruta</a>'
            . ' · <a class="text-theme-1 font-medium hover:underline" href="?page=visitantes&mode=editar&id=' . (int)$r['persona_id'] . '">Ver persona</a>';
        $data[] = [
            $render_pase($r, 'foto_primera', 'fecha_ini', 'Primer pase'),
            $render_pase($r, 'foto_ultima', 'fecha_fin_evidencia', 'Último pase'),
            persona_link(
                (int)$r['persona_id'],
                (string)$r['persona']['nombre'],
                (string)$r['persona']['cod_interno']
            ),
            $estado,
            (int)$r['num_estancias'],
            (int)$r['num_cruces'],
            (int)$r['num_camaras'],
            $esc(formato_duracion((int)$r['duracion_s'])),
            $acciones
        ];
    }
    dt_json($request, $total, $filtered, $data);
}

dt_json($request, 0, 0, [], 'Listado no soportado');
} catch (Throwable $exception) {
    error_log('DataTables endpoint failed for table ' . $table . ': ' . $exception->getMessage());
    http_response_code(500);
    dt_json($request, 0, 0, [], 'No se pudo cargar el listado');
}

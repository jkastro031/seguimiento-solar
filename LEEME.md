# Seguimiento de plantas solares (FusionSolar)

Programa que cada 30 minutos:

1. Consulta tus plantas en FusionSolar usando la **API oficial de Huawei**.
2. Guarda el historial en `seguimiento.db`: estado, producción diaria, inversores, strings y alarmas.
3. **Revisa los strings**: compara la corriente y el voltaje de cada string con los demás del mismo inversor.
4. **Te avisa por correo** cuando:
   - una planta se cae o vuelve;
   - un inversor está desconectado de día;
   - aparece una alarma grave;
   - un string rinde menos en 3 lecturas del mismo día.
5. Actualiza **`panel.html`**, la página de seguimiento. Ábrela con doble clic.

Para ver cómo se ve sin configurar nada, ejecuta `python seguimiento.py --demo` y abre `panel_demo.html`.
Esa página usa datos de demostración.

## Paso 1 – Crear el usuario de API en FusionSolar

El usuario normal de la web **no sirve** para la API. Necesitas un usuario "Northbound". Lo crea una cuenta con
rol de administrador o instalador de la empresa (SolardelNorte):

1. Entra a FusionSolar en la web.
2. Ve a **Sistema → Gestión de empresa → Gestión northbound**. En algunas versiones aparece como
   *Configuración de API* o *Northbound Management*.
3. Pulsa **Añadir**. Elige un nombre de usuario y una contraseña: esa contraseña es el "systemCode".
4. Asigna **todas las plantas** y activa los permisos de consulta: plantas, dispositivos, KPI y alarmas.
5. Guarda.

Si no te aparece esa opción, pídesela al instalador o al soporte de Huawei.
Pídeles "una cuenta de API Northbound (OpenAPI) para la empresa SolardelNorte".

## Paso 2 – Configurar

1. Copia `config.ejemplo.ini` y ponle de nombre `config.ini`.
2. Completa la sección `[fusionsolar]` con el usuario de API y su contraseña.
3. *(Opcional)* Completa la sección `[correo]` para recibir avisos:
   - Con Gmail necesitas una **contraseña de aplicación**. Créala en myaccount.google.com → Seguridad →
     Verificación en 2 pasos → Contraseñas de aplicaciones.
   - Pruébalo con `python seguimiento.py --probar-correo`.

## Paso 3 – Probar y programar

```powershell
python seguimiento.py
```

Si todo sale bien, se crea `panel.html`. Luego, para que corra solo cada 30 minutos:

```powershell
.\programar_tarea.ps1
```

El PC tiene que estar encendido para que corra. Si estuvo apagado, la tarea se pone al día cuando lo prendes.

## Cómo detecta un panel caído

Tus inversores miden **cada string**, no cada panel. Cuando un panel se cae (diodo de bypass quemado o panel en
corto), el voltaje de su string baja más o menos 1/N, donde N es la cantidad de paneles del string: un 10 % en un
string de 10 paneles.

El programa aprende cuál es la relación **normal** de cada string con los demás del mismo inversor. Si el inversor
tiene un solo string, lo compara con los otros inversores de la planta. Para eso usa los últimos 30 días con buen sol.
Si un string queda un 7 % o más por debajo de lo normal en 3 lecturas del mismo día, avisa con **Panel caído** y
calcula a cuántos paneles equivale.

- Al comparar strings en el mismo momento se cancelan las nubes y la temperatura.
- El voltaje baja cuando oscurece (amanecer, atardecer, muy nublado). Por eso el voltaje solo se juzga con
  **sol fuerte**: cuando el mejor string da al menos la mitad de su corriente máxima de los últimos 30 días.
- Lo normal se aprende **por hora del día**: una sombra que cae todas las tardes (un árbol, un poste) avisa los
  primeros días y después se toma como normal a esa hora.
- Un string más corto por diseño no da falsas alarmas: lo que cuenta es que cambie frente a su propia historia.
- Necesita unos 2 días de historia con sol. Mientras tanto usa umbrales fijos, menos sensibles.
- Para saber **cuál** panel del string es, hay que ir al sitio: medir el voltaje en circuito abierto (Voc) panel por
  panel o usar una cámara térmica (el panel malo se ve más caliente).

## Cosas a tener en cuenta

- **Límites de Huawei.** La API limita cuántas consultas haces. Cada 30 minutos está dentro de lo permitido.
  Si aparece "límite de consultas" en `seguimiento.log`, el programa lo intenta de nuevo en la siguiente ejecución.
- **Strings distintos a propósito.** Algunos strings pueden ser más cortos por diseño. Por ejemplo, PV3 de tennis park G11
  podría tener menos paneles. Si confirmas en sitio que está bien, agrégalo en `ignorar_strings`, por ejemplo
  `NS24BG069442:3`, y no se volverá a marcar.
- **Avisos repetidos.** Un problema que sigue activo se vuelve a avisar cada 24 horas, como recordatorio.
- **Historial.** `seguimiento.log` guarda cada ejecución y sus errores.

## Archivos

| Archivo | Qué es |
|---|---|
| `seguimiento.py` | Programa principal |
| `fusionsolar_api.py` | Conexión con la API de Huawei |
| `plantilla_panel.html` | Diseño de la página |
| `config.ejemplo.ini` | Configuración de ejemplo (cópiala como `config.ini`) |
| `programar_tarea.ps1` | Programa la ejecución automática en Windows |
| `panel.html` | La página de seguimiento, generada en cada ejecución |
| `seguimiento.db` | Base de datos con el historial |

## En la nube (GitHub), sin depender del PC

El archivo `.github/workflows/seguimiento.yml` hace todo en GitHub cada 30 minutos:
consulta FusionSolar, revisa los strings, avisa por correo y publica la página en GitHub Pages.

- **Página:** `https://<tu-usuario>.github.io/seguimiento-solar/`. Es **pública**: cualquiera con el enlace la ve.
- **Historial:** se guarda en la rama `datos` del repositorio. Contiene los mismos datos que la página, sin claves.
- **Claves:** van como *secretos* del repositorio, nunca en archivos:
  - `FS_USUARIO` y `FS_CODIGO_SISTEMA` (obligatorios).
  - `SMTP_USUARIO`, `SMTP_CLAVE` y `SMTP_PARA` (opcionales, para los correos).
- **Ejecutar a mano:** pestaña *Actions* → *Seguimiento solar* → *Run workflow*.
- **Pausa por inactividad:** GitHub pausa los flujos programados de repositorios sin actividad durante 60 días. Si
  llega un correo de GitHub avisando de eso, entra a *Actions* y pulsa *Enable workflow*.
- **Una sola fuente:** con la nube funcionando, apaga la tarea de Windows. Si las dos consultan a Huawei, se pasan del
  límite de consultas:

  ```powershell
  Disable-ScheduledTask -TaskName "Seguimiento solar"
  ```

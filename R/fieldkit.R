# Thin R wrappers for the shared field kit (inst/htmlwidgets/lib/babylonian-fieldkit).
# They only build the scene spec; the one JS runtime shared with Python renders it.

fieldkit_rowmajor <- function(x) {
  if (is.matrix(x)) {
    return(as.numeric(t(x)))
  }
  as.numeric(unlist(x, use.names = FALSE))
}

#' Pack numbers as a base64 float32 blob for the field kit
#'
#' Matrices are flattened row by row (one vertex per row). `NA` becomes NaN,
#' which the runtime treats as "no value".
#'
#' @param x Numeric vector, matrix or list of numbers.
#' @return A list `list(dtype = "f32", b64 = ...)`.
#' @export
encode_f32 <- function(x) {
  values <- fieldkit_rowmajor(x)
  values[is.na(values)] <- NaN
  bytes <- writeBin(values, raw(), size = 4L, endian = "little")
  list(dtype = "f32", b64 = jsonlite::base64_enc(bytes))
}

#' @rdname encode_f32
#' @export
encode_u32 <- function(x) {
  values <- fieldkit_rowmajor(x)
  if (any(is.na(values)) || any(values < 0)) {
    stop("encode_u32() needs non-negative integers.", call. = FALSE)
  }
  # write as two 16-bit halves so values above .Machine$integer.max survive
  lo <- as.integer(values %% 65536)
  hi <- as.integer(values %/% 65536)
  bytes <- writeBin(as.vector(rbind(lo, hi)), raw(), size = 2L, endian = "little")
  list(dtype = "u32", b64 = jsonlite::base64_enc(bytes))
}

fieldkit_is_blob <- function(x) is.list(x) && !is.null(x$b64)

# One flat array (or blob) per phase. Accepts a list of matrices / vectors / blobs
# (one per phase), or a single matrix / vector (one phase).
fieldkit_phases <- function(x, encode = TRUE, name = "values") {
  if (is.null(x)) {
    return(NULL)
  }
  if (fieldkit_is_blob(x)) {
    return(list(x))
  }
  items <- if (is.list(x) && !is.data.frame(x)) x else list(x)
  if (!length(items)) {
    stop(sprintf("`%s` is empty.", name), call. = FALSE)
  }
  lapply(items, function(item) {
    if (fieldkit_is_blob(item)) {
      return(item)
    }
    if (isTRUE(encode)) encode_f32(item) else I(fieldkit_rowmajor(item))
  })
}

fieldkit_source <- function(x, encode = TRUE, name = "positions") {
  if (is.character(x) && length(x) == 1L) {
    return(x)
  }
  if (is.list(x) && !is.null(x$layers)) {
    return(list(embed = x))
  }
  if (is.list(x) && !is.null(x$embed)) {
    return(list(embed = x$embed))
  }
  fieldkit_phases(x, encode = encode, name = name)
}

fieldkit_compact <- function(x) {
  x[!vapply(x, is.null, logical(1))]
}

#' Colour ramp made of value bands
#'
#' @param bands List of bands ordered low to high, each `list(to = upper, color = "#hex")`;
#'   leave `to` out (or `Inf`) for the open top band. An optional `label` is used by
#'   [band_legend3d()].
#' @param soft Width, in field units, of a smooth blend centred on each band edge
#'   (`NULL` for hard steps).
#' @param n Number of ramp samples.
#' @return A ramp spec for [field_material3d()].
#' @export
band_ramp3d <- function(bands, soft = NULL, n = 256L) {
  clean <- lapply(bands, function(b) {
    if (is.null(b$color)) stop("Each band needs a `color`.", call. = FALSE)
    out <- list(color = as.character(b$color))
    if (!is.null(b$to) && is.finite(b$to)) out$to <- as.numeric(b$to)
    if (!is.null(b$label)) out$label <- as.character(b$label)
    out
  })
  fieldkit_compact(list(bands = clean, soft = if (!is.null(soft)) as.numeric(soft), n = as.integer(n)))
}

#' Legend overlay listing colour bands
#'
#' @inheritParams band_ramp3d
#' @param title,caption Optional text above / below the swatches.
#' @export
band_legend3d <- function(bands, title = NULL, caption = NULL) {
  fieldkit_compact(list(type = "bands", bands = band_ramp3d(bands)$bands, title = title, caption = caption))
}

#' Field material: colour a surface by its per-vertex scalar
#'
#' @param ramp A character vector of colours, `list(stops = list(list(t, color), ...))`
#'   or [band_ramp3d()].
#' @param limits Field values mapped to the two ends of the ramp.
#' @param contours `"band_edges"` or numeric field values to draw iso-lines at.
#' @param lighting `"studio"` (key + fill + specular + rim), `"none"` or a list overriding
#'   `key`, `fill`, `ambient`, `key_strength`, `fill_strength`, `specular`, `shininess`,
#'   `rim`, `rim_power`, `rim_white`.
#' @param contour_color,contour_strength,contour_width Iso-line styling.
#' @param dim_color,dim_strength Colour that a `dim` channel of 1 fades towards.
#' @param clip_above Discard fragments whose field exceeds this value.
#' @param alpha,double_sided,depth_write,depth_test,polygon_offset Raster state.
#' @export
field_material3d <- function(ramp, limits = c(0, 1), contours = NULL, lighting = "studio",
                             contour_color = NULL, contour_strength = NULL, contour_width = NULL,
                             dim_color = NULL, dim_strength = NULL, clip_above = NULL,
                             alpha = 1, double_sided = TRUE, depth_write = NULL,
                             depth_test = NULL, polygon_offset = NULL) {
  if (is.character(ramp)) ramp <- list(colors = I(ramp))
  limits <- as.numeric(limits)
  if (length(limits) != 2L || !(limits[2] > limits[1])) {
    stop("`limits` must be two increasing numbers.", call. = FALSE)
  }
  fieldkit_compact(list(
    type = "field", ramp = ramp, limits = limits,
    contours = if (is.numeric(contours)) I(contours) else contours,
    lighting = lighting, contour_color = contour_color, contour_strength = contour_strength,
    contour_width = contour_width, dim_color = dim_color, dim_strength = dim_strength,
    clip_above = clip_above, alpha = alpha, double_sided = double_sided,
    depth_write = depth_write, depth_test = depth_test, polygon_offset = polygon_offset
  ))
}

#' Plain lit or unlit surface material (also for translucent ghosts)
#'
#' @param color Albedo colour.
#' @param alpha Opacity; below 1 the surface is drawn as a ghost without depth writes.
#' @param shading `"standard"` (physically based, three.js MeshStandardMaterial maths) or
#'   `"basic"` (unlit).
#' @param normals `FALSE` shades as a surface without normals (ambient + hemisphere only).
#' @param roughness,metalness PBR parameters.
#' @param depth_write,depth_test,double_sided,tone_mapping Raster state.
#' @param light_rig Optional per-material light rig (see [render_options3d()]).
#' @export
surface_material3d <- function(color = "#cccccc", alpha = 1, shading = c("standard", "basic"),
                               normals = TRUE, roughness = 0.8, metalness = 0,
                               depth_write = NULL, depth_test = NULL, double_sided = TRUE,
                               tone_mapping = NULL, light_rig = NULL) {
  shading <- match.arg(shading)
  fieldkit_compact(list(
    type = "surface", color = color, alpha = alpha, shading = shading, normals = normals,
    roughness = roughness, metalness = metalness, double_sided = double_sided,
    depth_write = depth_write, depth_test = depth_test, tone_mapping = tone_mapping,
    light_rig = light_rig
  ))
}

#' Constant-pixel-width lines riding on an animated surface
#'
#' @param edges `"grid"`, `"outer_grid"`, `"inner_grid"`, `"quads"`, `"triangles"` or a
#'   two-column matrix of vertex index pairs (0-based).
#' @param color,alpha,width_px Line look.
#' @param depth_test,depth_write,depth_bias,render_order,tone_mapping Raster state.
#' @export
surface_lines3d <- function(edges = "grid", color = "#ffffff", alpha = 1, width_px = 1,
                            depth_test = NULL, depth_write = NULL, depth_bias = NULL,
                            render_order = NULL, tone_mapping = NULL) {
  if (is.character(edges)) {
    kinds <- c("grid", "outer_grid", "inner_grid", "quads", "triangles")
    if (!edges %in% kinds) stop("`edges` must be one of ", paste(kinds, collapse = ", "), call. = FALSE)
  } else {
    edges <- as.integer(fieldkit_rowmajor(edges))
    if (length(edges) %% 2L) stop("`edges` needs index pairs.", call. = FALSE)
    edges <- I(edges)
  }
  fieldkit_compact(list(
    edges = edges, color = color, alpha = alpha, width_px = width_px,
    depth_test = depth_test, depth_write = depth_write, depth_bias = depth_bias,
    render_order = render_order, tone_mapping = tone_mapping
  ))
}

#' A surface whose vertices and field change through a cycle
#'
#' @param positions A list with one `n x 3` matrix per phase (or one matrix), the name of a
#'   geometry given to [fieldkit_scene3d()], or an embedding from [grid_embed3d()].
#' @param name Unique name (used by the JS API, e.g. `setVisible(name, false)`).
#' @param indices Triangle indices (0-based; matrix with one triangle per row, or vector).
#' @param grid `list(rows, cols, wrap_cols = TRUE, subdivide = 1, cap = FALSE)` for vertices
#'   on a row-major structured grid; `subdivide` refines with Catmull-Rom splines.
#' @param quad_grid `list(rows, cols)` for an unrefined surface on a row-major grid; enables
#'   `surface_lines3d("quads")`.
#' @param inner A second grid layer: the surface becomes a solid wall.
#' @param field,inner_field,dim,clip Per-vertex scalars, one vector or one per phase.
#' @param material [field_material3d()] or [surface_material3d()].
#' @param lines List of [surface_lines3d()] specs.
#' @param views View names this surface appears in (default all).
#' @param clock `NULL` follows the view's clock; a number pins the surface to a phase.
#' @param render_order Higher draws later.
#' @param depth_bias Push the surface this far from the camera in the depth test.
#' @param visible,groups Initial visibility and group names for the JS API.
#' @param reverse_winding Flip triangle winding.
#' @param encode Send arrays as base64 float32 (smaller pages).
#' @export
animated_surface3d <- function(positions, name, indices = NULL, grid = NULL, quad_grid = NULL, inner = NULL,
                               field = NULL, inner_field = NULL, dim = NULL, clip = NULL,
                               material = surface_material3d(), lines = NULL, views = NULL,
                               clock = NULL, render_order = NULL, depth_bias = NULL,
                               visible = TRUE, groups = NULL, reverse_winding = FALSE,
                               encode = TRUE) {
  if (!is.null(inner) && is.null(grid)) stop("`inner` needs a `grid`.", call. = FALSE)
  if (!is.null(grid) && (is.null(grid$rows) || is.null(grid$cols))) {
    stop("`grid` needs `rows` and `cols`.", call. = FALSE)
  }
  values <- fieldkit_compact(list(
    values = fieldkit_phases(field, encode, "field"),
    inner_values = fieldkit_phases(inner_field, encode, "inner_field"),
    dim = fieldkit_phases(dim, encode, "dim"),
    clip = fieldkit_phases(clip, encode, "clip")
  ))
  if (identical(material$type, "field") && is.null(values$values)) {
    stop("A field material needs `field` values.", call. = FALSE)
  }
  if (is.numeric(clock)) clock <- list(phase = clock)
  obj <- list(
    type = "animated_surface3d",
    name = as.character(name),
    positions = fieldkit_source(positions, encode),
    grid = grid,
    quad_grid = quad_grid,
    indices = if (!is.null(indices)) {
      if (isTRUE(encode)) encode_u32(indices) else I(as.integer(fieldkit_rowmajor(indices)))
    },
    shell = if (!is.null(inner)) list(inner = fieldkit_source(inner, encode, "inner")),
    field = if (length(values)) values,
    material = material,
    lines = lines,
    views = if (!is.null(views)) I(as.character(views)),
    clock = clock,
    render_order = render_order,
    depth_bias = depth_bias,
    visible = if (!isTRUE(visible)) FALSE,
    groups = if (!is.null(groups)) I(as.character(groups)),
    reverse_winding = if (isTRUE(reverse_winding)) TRUE
  )
  structure(fieldkit_compact(obj), class = c("babylon_fieldkit", "list"))
}

#' Static lines with a constant on-screen width
#'
#' @param points `n x 3` matrix.
#' @param name Unique name.
#' @param segments Optional two-column matrix of 0-based index pairs; otherwise consecutive
#'   pairs (or every point to the next with `strip = TRUE`).
#' @param strip Join each point to the next.
#' @param color,alpha,width_px,depth_test,render_order Line look and raster state.
#' @param views,visible,groups As for [animated_surface3d()].
#' @export
wide_lines3d <- function(points, name, segments = NULL, strip = FALSE, color = "#ffffff",
                         alpha = 1, width_px = 2, depth_test = NULL, render_order = NULL,
                         views = NULL, visible = TRUE, groups = NULL) {
  pts <- fieldkit_rowmajor(points)
  if (length(pts) %% 3L) stop("`points` needs three coordinates per point.", call. = FALSE)
  structure(fieldkit_compact(list(
    type = "wide_lines3d", name = as.character(name), points = I(pts),
    segments = if (!is.null(segments)) I(as.integer(fieldkit_rowmajor(segments))),
    strip = if (isTRUE(strip)) TRUE,
    color = color, alpha = alpha, width_px = width_px, depth_test = depth_test,
    render_order = render_order, views = if (!is.null(views)) I(as.character(views)),
    visible = if (!isTRUE(visible)) FALSE, groups = if (!is.null(groups)) I(as.character(groups))
  )), class = c("babylon_fieldkit", "list"))
}

#' Embed points in a structured grid shell so they follow its motion
#'
#' @param params `n x 3` matrix of (fractional row, fractional column, depth t).
#' @param rows,cols Grid size of the layers.
#' @param layers Two geometry sources (names or per-phase lists): t = 0 and t = 1.
#' @param wrap_cols Columns wrap around (a closed ring).
#' @param encode Send arrays as base64 blobs.
#' @return An embedding usable as `positions` in [animated_surface3d()].
#' @export
grid_embed3d <- function(params, rows, cols, layers, wrap_cols = TRUE, encode = TRUE) {
  p <- matrix(fieldkit_rowmajor(params), ncol = 3L, byrow = TRUE)
  r <- p[, 1]; cc <- p[, 2]
  row <- floor(r); u <- r - row
  top <- row >= rows - 1
  row[top] <- rows - 2; u[top] <- 1
  low <- row < 0
  row[low] <- 0; u[low] <- 0
  if (isTRUE(wrap_cols)) {
    col <- floor(cc) %% cols; v <- cc - floor(cc); cn <- (col + 1) %% cols
  } else {
    col <- pmin(pmax(floor(cc), 0), cols - 2); v <- pmin(pmax(cc - col, 0), 1); cn <- col + 1
  }
  index <- as.vector(rbind(row * cols + col, (row + 1) * cols + col, (row + 1) * cols + cn, row * cols + cn))
  weight <- as.vector(rbind((1 - u) * (1 - v), u * (1 - v), u * v, (1 - u) * v))
  layers <- lapply(layers, function(l) fieldkit_source(l, encode, "layer"))
  list(
    layers = layers, corners = 4L,
    index = if (isTRUE(encode)) encode_u32(index) else I(as.integer(index)),
    weight = if (isTRUE(encode)) encode_f32(weight) else I(weight),
    t = if (isTRUE(encode)) encode_f32(p[, 3]) else I(p[, 3])
  )
}

#' A view of the scene for side-by-side layouts
#'
#' @param name Unique view name.
#' @param label Caption drawn in the view's corner.
#' @param clock `"live"` follows playback; a number holds the view at that phase.
#' @param legend Optional legend, e.g. [band_legend3d()].
#' @export
view3d <- function(name, label = NULL, clock = "live", legend = NULL) {
  fieldkit_compact(list(
    name = as.character(name), label = label,
    clock = if (is.numeric(clock)) list(phase = clock) else if (!identical(clock, "live")) clock,
    legend = legend
  ))
}

#' Named camera pose: direction from the target, and screen-up
#'
#' @param direction Where the camera sits relative to the target.
#' @param up Screen-up direction (need not be orthogonal to `direction`).
#' @param label,hint Button text and tooltip.
#' @param target,distance Optional per-preset overrides.
#' @export
camera_preset3d <- function(direction, up, label = NULL, hint = NULL, target = NULL, distance = NULL) {
  unit <- function(v, what) {
    v <- as.numeric(v)
    if (length(v) != 3L || sqrt(sum(v^2)) == 0) stop("`", what, "` needs three non-zero components.", call. = FALSE)
    v / sqrt(sum(v^2))
  }
  fieldkit_compact(list(direction = unit(direction, "direction"), up = unit(up, "up"),
                        label = label, hint = hint, target = target, distance = distance))
}

#' Colour pipeline and light rig for field-kit scenes
#'
#' @param tone_mapping `"aces"` (three.js / react-three-fiber default) or `"none"`.
#' @param exposure Tone-mapping exposure.
#' @param device_pixel_ratio `"auto"` or a number.
#' @param max_device_pixel_ratio Cap for `"auto"`.
#' @param light_rig `list(ambient = list(color, intensity), hemisphere = list(sky, ground,
#'   intensity, direction), directional = list(list(position, color, intensity), ...))`.
#' @export
render_options3d <- function(tone_mapping = c("aces", "none"), exposure = 1,
                             device_pixel_ratio = "auto", max_device_pixel_ratio = 2,
                             light_rig = NULL) {
  fieldkit_compact(list(tone_mapping = match.arg(tone_mapping), exposure = exposure,
                        device_pixel_ratio = device_pixel_ratio,
                        max_device_pixel_ratio = max_device_pixel_ratio, light_rig = light_rig))
}

#' Scene settings for playback, synced views, camera presets and rendering
#'
#' Pass the result as `scene` to [babylon()]. Every animated view gets a play / pause +
#' scrub bar unless `transport = FALSE`; host pages drive the same clock through the JS API
#' (`el.babylonian` / `window.Babylonian.get(id)`).
#'
#' @param n_phases Frames in one cycle (`NULL` for a static scene).
#' @param fps,phase,autoplay,loop Clock settings.
#' @param marks Named phases, e.g. `list(list(at = 19, label = "ED"))`.
#' @param transport `TRUE`, `FALSE` or `list(position, overlay, theme)`.
#' @param views List of [view3d()]; `layout` picks which show.
#' @param layout Character vector of view names.
#' @param presets Named list of [camera_preset3d()]; `preset` is the starting pose.
#' @param preset Starting preset name.
#' @param fov_deg,near,far,target,distance,tween_ms,show_presets Camera settings.
#' @param geometries Named per-phase vertex sources shared by name.
#' @param render [render_options3d()].
#' @param background Canvas colour.
#' @param theme Overlay theme (background, color, muted, accent, border, track, font).
#' @param post_message Let a host page drive the widget with `postMessage`.
#' @param axes Draw the default axes box.
#' @export
fieldkit_scene3d <- function(n_phases = NULL, fps = 12, phase = 0, autoplay = FALSE, loop = TRUE,
                             marks = NULL, transport = TRUE, views = NULL, layout = NULL,
                             presets = NULL, preset = NULL, fov_deg = NULL, near = NULL,
                             far = NULL, target = NULL, distance = NULL, tween_ms = NULL,
                             show_presets = TRUE, geometries = NULL, render = render_options3d(),
                             background = NULL, theme = NULL, post_message = FALSE, axes = FALSE) {
  if (!is.null(preset) && is.null(presets[[preset]])) stop("Unknown preset `", preset, "`.", call. = FALSE)
  if (!is.null(views)) {
    names_ <- vapply(views, function(v) v$name, character(1))
    if (anyDuplicated(names_)) stop("View names must be unique.", call. = FALSE)
    if (!is.null(layout) && !all(layout %in% names_)) stop("`layout` names a view that does not exist.", call. = FALSE)
  }
  playback <- if (!is.null(n_phases)) list(
    n_phases = as.integer(n_phases), fps = fps, phase = phase, autoplay = autoplay, loop = loop,
    marks = marks %||% list(), transport = transport
  )
  camera <- fieldkit_compact(list(
    presets = presets, preset = preset, fov_deg = fov_deg, near = near, far = far,
    target = target, distance = distance, tween_ms = tween_ms,
    show_presets = if (!is.null(presets)) show_presets
  ))
  fieldkit_compact(list(
    axes = axes,
    playback = playback,
    views = views,
    layout = if (!is.null(layout)) list(views = I(as.character(layout))),
    camera = if (length(camera)) camera,
    geometries = if (!is.null(geometries)) lapply(geometries, function(g) {
      src <- fieldkit_source(g)
      if (is.character(src) || !is.null(src$embed)) src else list(phases = src)
    }),
    render = render,
    view = if (!is.null(background)) list(bg = background),
    theme = theme,
    api = if (isTRUE(post_message)) list(post_message = TRUE)
  ))
}

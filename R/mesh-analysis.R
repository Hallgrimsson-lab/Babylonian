#' Visualize per-vertex mesh differences as a heatmap
#'
#' This compares two matching-topology meshes vertex-by-vertex, colors the
#' reference mesh by signed displacement along the reference vertex normals
#' using a Babylon shader, and can optionally overlay colored displacement
#' vectors plus a displaced wireframe.
#'
#' @param reference A `mesh3d` or `babylon_mesh` object used as the base mesh.
#' @param target A `mesh3d` or `babylon_mesh` object with matching topology.
#'   Defaults to `NULL` when `distvec` is used instead.
#' @param distvec Optional signed per-vertex distance vector. When supplied,
#'   `meshDist()` uses the reference mesh normals to map values onto the
#'   heatmap and optional displacement vectors.
#' @param colorramp Color ramp used for the heatmap. Accepts R color vectors,
#'   including named colors and hex strings.
#' @param palette Deprecated alias for `colorramp`.
#' @param limits Optional numeric range used to clamp the heatmap scale. When
#'   omitted, the default heatmap scale is symmetric around zero.
#' @param from Optional lower bound for the heatmap scale. Values below this
#'   bound inherit the minimum color.
#' @param to Optional upper bound for the heatmap scale. Values above this
#'   bound inherit the maximum color.
#' @param displace Whether to show per-vertex displacement vectors. Use `TRUE`
#'   for a scale factor of 1, `FALSE` to disable, or a numeric scalar to scale
#'   the displacement vectors.
#' @param alpha Optional transparency for the reference heatmap surface.
#' @param add Whether to add the result to the current Babylonian scene. Use
#'   `add = FALSE` to start a fresh scene.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#' @param legend_orientation Orientation of the on-canvas colour bar:
#'   `"horizontal"` (default) or `"vertical"`.
#' @param legend_position Corner for the on-canvas colour bar: `"topright"`
#'   (default), `"topleft"`, `"bottomleft"`, `"bottomright"`, or a numeric
#'   `c(x, y)` offset in pixels from the top-left of the canvas.
#' @param ... Reserved for future mesh-distance options.
#'
#' @export
meshDist <- function(
  reference,
  target = NULL,
  distvec = NULL,
  colorramp = c("#1d4ed8", "#f8fafc", "#b91c1c"),
  palette = NULL,
  limits = NULL,
  from = NULL,
  to = NULL,
  displace = FALSE,
  alpha = NULL,
  add = FALSE,
  axes = TRUE,
  nticks = 5,
  legend_orientation = c("horizontal", "vertical"),
  legend_position = "topright",
  ...
) {
  legend_orientation <- match.arg(legend_orientation)

  meshdist_data <- compute_meshdist_data(
    reference = reference,
    target = target,
    distvec = distvec,
    colorramp = colorramp,
    palette = palette,
    limits = limits,
    from = from,
    to = to,
    alpha = alpha
  )
  meshdist_data$legend_orientation <- legend_orientation
  meshdist_data$legend_position <- legend_position

  heatmap_mesh <- meshdist_shader_mesh(meshdist_data)

  objects <- list(heatmap_mesh)
  displace_scale <- normalize_displace_scale(displace)

  if (!identical(displace_scale, 0)) {
    displaced_vertices <- meshdist_data$reference_vertices + meshdist_data$displacement * displace_scale

    segment_points <- matrix(NA_real_, nrow = nrow(meshdist_data$reference_vertices) * 2L, ncol = 3L)
    segment_points[seq(1L, nrow(segment_points), by = 2L), ] <- meshdist_data$reference_vertices
    segment_points[seq(2L, nrow(segment_points), by = 2L), ] <- displaced_vertices

    displacement_segments <- structure(
      list(
        type = "segments3d",
        points = unname(segment_points),
        color = meshdist_data$colors,
        alpha = 1,
        # NULL keeps these as thin screen-space lines. Under `size_mode`
        # "world" an explicit width would be read as a tube radius in scene
        # units, which would render displacement vectors as fat tubes.
        width = NULL,
        size_mode = "world"
      ),
      class = c("babylon_segments", "list")
    )

    objects[[length(objects) + 1L]] <- displacement_segments
  }

  widget <- append_scene_objects(objects, add = add, axes = axes, nticks = nticks)
  attr(widget, "mesh_distance") <- list(
    distances = meshdist_data$signed_distances,
    magnitudes = meshdist_data$magnitudes,
    colors = meshdist_data$colors,
    limits = meshdist_data$limits,
    displacement = meshdist_data$displacement,
    mode = meshdist_data$mode,
    scale_plot = list(
      title = "Difference Scale",
      subtitle = "Signed displacement",
      colorramp = meshdist_data$colorramp,
      palette = meshdist_data$colorramp,
      from = meshdist_data$limits[1],
      to = meshdist_data$limits[2],
      breaks = c(meshdist_data$limits[1], mean(meshdist_data$limits), meshdist_data$limits[2]),
      labels = format(signif(c(meshdist_data$limits[1], mean(meshdist_data$limits), meshdist_data$limits[2]), 4), trim = TRUE)
    )
  )
  widget
}

meshdist_shader_mesh <- function(meshdist_data) {
  # Encode signed distance into the normal channel as (val, 0, 0) per vertex
  sd <- meshdist_data$signed_distances
  encoded_normals <- as.numeric(rbind(sd, 0, 0))

  structure(
    list(
      type = "mesh3d",
      name = meshdist_data$reference_mesh$name,
      vertices = meshdist_data$reference_mesh$vertices,
      indices = meshdist_data$reference_mesh$indices,
      normals = encoded_normals,
      material = comparison_heatmap_material(
        colorramp = meshdist_data$colorramp,
        limits = meshdist_data$limits,
        alpha = meshdist_data$alpha
      ),
      heatmap_legend = list(
        title = "Difference Scale",
        subtitle = "Signed displacement",
        colorramp = meshdist_data$colorramp,
        diff_min = meshdist_data$limits[1],
        diff_max = meshdist_data$limits[2],
        orientation = meshdist_data$legend_orientation %||% "horizontal",
        position = meshdist_data$legend_position %||% "topright"
      )
    ),
    class = c("babylon_mesh", "list")
  )
}

comparison_heatmap_material <- function(colorramp, limits, alpha) {
  shader_material3d(
    name = "comparisonHeatmap",
    vertex = heatmap_vertex_shader(),
    fragment = heatmap_fragment_shader(),
    attributes = c("position", "normal"),
    uniforms = list(
      diffMin = limits[1],
      diffMax = limits[2],
      alpha = alpha,
      useLighting = 0
    ),
    textures = list(
      colorRamp = list(
        type = "gradient",
        colors = unname(colorramp),
        width = 256L,
        height = 1L
      )
    ),
    alpha = alpha,
    backface_culling = FALSE
  )
}

.read_glsl <- function(name) {
  path <- system.file("glsl", name, package = "Babylonian")
  if (!nzchar(path)) stop("GLSL file not found: ", name, call. = FALSE)
  paste(readLines(path, warn = FALSE), collapse = "\n")
}

heatmap_vertex_shader <- function() {
  .read_glsl("heatmap.vert")
}

heatmap_fragment_shader <- function() {
  .read_glsl("heatmap.frag")
}

#' Plot the `meshDist()` color scale as a 2D ggplot
#'
#' This computes the same signed-distance range and color ramp as [meshDist()],
#' but returns only a 2D scale bar plot instead of rendering the 3D scene.
#'
#' @inheritParams meshDist
#' @param orientation `"horizontal"` (default) draws value along the x axis;
#'   `"vertical"` draws it up the y axis with the labels on the right, which
#'   suits placing the bar beside a tall figure.
#' @param title,subtitle Plot labels. Override these when the scale is not a
#'   signed displacement (e.g. `title = "Wall thickness"`, `subtitle = "mm"`).
#'
#' @export
heatmap_scale <- function(
  reference,
  target = NULL,
  distvec = NULL,
  colorramp = c("#1d4ed8", "#f8fafc", "#b91c1c"),
  palette = NULL,
  limits = NULL,
  from = NULL,
  to = NULL,
  displace = FALSE,
  alpha = NULL,
  add = FALSE,
  axes = TRUE,
  nticks = 5,
  orientation = c("horizontal", "vertical"),
  title = "Difference Scale",
  subtitle = "Signed displacement",
  ...
) {
  orientation <- match.arg(orientation)
  if (!requireNamespace("ggplot2", quietly = TRUE)) {
    stop("Package 'ggplot2' is required for `heatmap_scale()`.", call. = FALSE)
  }

  meshdist_data <- compute_meshdist_data(
    reference = reference,
    target = target,
    distvec = distvec,
    colorramp = colorramp,
    palette = palette,
    limits = limits,
    from = from,
    to = to,
    alpha = alpha
  )

  values <- seq(meshdist_data$limits[1], meshdist_data$limits[2], length.out = 256L)
  # Breaks at the two ends, plus zero when the scale actually spans it -- a
  # sequential (0-anchored or all-positive) scale has no meaningful midpoint to
  # mark, so do not force one in.
  breaks <- unique(sort(c(meshdist_data$limits,
                          if (prod(meshdist_data$limits) < 0) 0 else NULL)))

  common <- list(
    ggplot2::geom_raster(),
    ggplot2::scale_fill_gradientn(colors = meshdist_data$colorramp,
                                  limits = meshdist_data$limits, guide = "none"),
    ggplot2::labs(title = title, subtitle = subtitle, x = NULL, y = NULL),
    ggplot2::theme_minimal(base_size = 11)
  )

  if (orientation == "vertical") {
    # value runs up the y axis; the bar is one raster column wide
    scale_df <- data.frame(x = 1, y = values, fill = values)
    ggplot2::ggplot(scale_df, ggplot2::aes(x = x, y = y, fill = fill)) +
      common +
      ggplot2::scale_y_continuous(breaks = breaks, position = "right",
                                  expand = c(0, 0)) +
      ggplot2::scale_x_continuous(expand = c(0, 0)) +
      ggplot2::theme(
        panel.grid = ggplot2::element_blank(),
        axis.text.x = ggplot2::element_blank(),
        axis.ticks.x = ggplot2::element_blank(),
        axis.title = ggplot2::element_blank(),
        plot.title.position = "plot"
      )
  } else {
    scale_df <- data.frame(x = values, y = 1, fill = values)
    ggplot2::ggplot(scale_df, ggplot2::aes(x = x, y = y, fill = fill)) +
      common +
      ggplot2::scale_x_continuous(breaks = breaks, expand = c(0, 0)) +
      ggplot2::scale_y_continuous(expand = c(0, 0)) +
      ggplot2::theme(
        panel.grid = ggplot2::element_blank(),
        axis.text.y = ggplot2::element_blank(),
        axis.ticks.y = ggplot2::element_blank(),
        axis.title = ggplot2::element_blank(),
        plot.title.position = "plot"
      )
  }
}

compute_meshdist_data <- function(reference, target = NULL, distvec = NULL, colorramp, palette = NULL, limits = NULL, from = NULL, to = NULL, alpha = NULL) {
  if (!is.null(palette)) {
    colorramp <- palette
  }

  reference_mesh <- normalize_meshdist_mesh(reference, "reference")
  reference_vertices <- mesh_vertex_matrix(reference_mesh)
  reference_normals <- vertex_normals_from_mesh(reference_mesh)
  meshdist_input <- resolve_meshdist_input(
    reference_mesh = reference_mesh,
    reference_vertices = reference_vertices,
    reference_normals = reference_normals,
    target = target,
    distvec = distvec
  )

  scale_limits <- resolve_meshdist_limits(meshdist_input$signed_distances, limits = limits, from = from, to = to)
  normalized_colorramp <- normalize_heatmap_colorramp(colorramp)

  list(
    reference_mesh = reference_mesh,
    reference_vertices = reference_vertices,
    reference_normals = reference_normals,
    target_vertices = meshdist_input$target_vertices,
    displacement = meshdist_input$displacement,
    signed_distances = meshdist_input$signed_distances,
    magnitudes = meshdist_input$magnitudes,
    mode = meshdist_input$mode,
    limits = scale_limits,
    colorramp = normalized_colorramp,
    colors = map_numeric_to_colors(meshdist_input$signed_distances, palette = normalized_colorramp, limits = scale_limits),
    alpha = if (is.null(alpha)) {
      if (is.null(reference_mesh$alpha)) 1 else reference_mesh$alpha
    } else {
      normalize_alpha_value(alpha)
    }
  )
}

resolve_meshdist_input <- function(reference_mesh, reference_vertices, reference_normals, target = NULL, distvec = NULL) {
  if (is.null(target) && is.null(distvec)) {
    stop("Provide either `target` or `distvec` to `meshDist()`.", call. = FALSE)
  }

  if (!is.null(target) && !is.null(distvec)) {
    stop("Supply only one of `target` or `distvec` to `meshDist()`.", call. = FALSE)
  }

  if (!is.null(distvec)) {
    signed_distances <- normalize_distvec(distvec, nrow(reference_vertices))
    displacement <- reference_normals * signed_distances

    return(list(
      mode = "distvec",
      target_vertices = reference_vertices + displacement,
      displacement = displacement,
      signed_distances = signed_distances,
      magnitudes = abs(signed_distances)
    ))
  }

  target_mesh <- normalize_meshdist_mesh(target, "target")
  target_vertices <- mesh_vertex_matrix(target_mesh)

  if (nrow(reference_vertices) != nrow(target_vertices)) {
    stop("`reference` and `target` must contain the same number of vertices.", call. = FALSE)
  }

  if (!identical(reference_mesh$indices, target_mesh$indices)) {
    stop("`reference` and `target` must use identical triangle topology for `meshDist()`.", call. = FALSE)
  }

  displacement <- target_vertices - reference_vertices

  list(
    mode = "target",
    target_vertices = target_vertices,
    displacement = displacement,
    signed_distances = rowSums(displacement * reference_normals),
    magnitudes = sqrt(rowSums(displacement ^ 2))
  )
}

normalize_meshdist_mesh <- function(x, arg) {
  mesh <- normalize_scene_object(x)

  if (!is.list(mesh) || !identical(mesh$type, "mesh3d")) {
    stop(sprintf("`%s` must be a `mesh3d` or `babylon_mesh` object.", arg), call. = FALSE)
  }

  mesh
}

normalize_distvec <- function(x, n) {
  if (!is.numeric(x) || length(x) != n || any(!is.finite(x))) {
    stop("`distvec` must be a finite numeric vector with one value per reference vertex.", call. = FALSE)
  }

  as.numeric(x)
}

normalize_numeric_limits <- function(x, limits = NULL) {
  if (is.null(limits)) {
    limits <- range(x, na.rm = TRUE, finite = TRUE)
  }

  if (!is.numeric(limits) || length(limits) != 2L || any(!is.finite(limits))) {
    stop("`limits` must be `NULL` or a finite numeric vector of length 2.", call. = FALSE)
  }

  limits <- sort(as.numeric(limits))
  if (identical(limits[1], limits[2])) {
    limits <- limits + c(-0.5, 0.5)
  }

  limits
}

resolve_meshdist_limits <- function(x, limits = NULL, from = NULL, to = NULL) {
  if (is.null(limits)) {
    scale_limits <- symmetric_meshdist_limits(x)
  } else {
    scale_limits <- normalize_numeric_limits(x, limits)
  }

  if (!is.null(from)) {
    scale_limits[1] <- normalize_heatmap_limit(from, "from")
  }

  if (!is.null(to)) {
    scale_limits[2] <- normalize_heatmap_limit(to, "to")
  }

  if (scale_limits[1] > scale_limits[2]) {
    stop("`from` must be less than or equal to `to`.", call. = FALSE)
  }

  if (identical(scale_limits[1], scale_limits[2])) {
    scale_limits <- scale_limits + c(-0.5, 0.5)
  }

  scale_limits
}

symmetric_meshdist_limits <- function(x) {
  finite_x <- x[is.finite(x)]
  if (!length(finite_x)) {
    return(c(-0.5, 0.5))
  }

  max_abs <- max(abs(finite_x))
  if (!is.finite(max_abs) || identical(max_abs, 0)) {
    return(c(-0.5, 0.5))
  }

  c(-max_abs, max_abs)
}

normalize_heatmap_limit <- function(x, name) {
  if (!is.numeric(x) || !length(x) || !is.finite(x[[1]])) {
    stop(sprintf("`%s` must be a finite numeric scalar.", name), call. = FALSE)
  }

  as.numeric(x[[1]])
}

map_numeric_to_colors <- function(x, palette, limits) {
  if (!length(palette)) {
    stop("`palette` must contain at least one color.", call. = FALSE)
  }

  ramp <- grDevices::colorRampPalette(unname(vapply(palette, normalize_babylon_color, character(1))))(256L)
  scaled <- (x - limits[1]) / diff(limits)
  scaled <- pmax(0, pmin(1, scaled))
  indices <- pmax(1L, pmin(256L, as.integer(floor(scaled * 255)) + 1L))
  colors <- ramp[indices]
  colors[is.na(x)] <- "#808080"
  unname(colors)
}

normalize_heatmap_colorramp <- function(colorramp) {
  if (!length(colorramp)) {
    stop("`colorramp` must contain at least one color.", call. = FALSE)
  }

  colorramp <- unname(vapply(colorramp, normalize_babylon_color, character(1)))
  if (length(colorramp) == 1L) {
    return(rep(colorramp, 2L))
  }

  colorramp
}

normalize_heatmap_palette <- function(palette) {
  if (!length(palette)) {
    stop("`palette` must contain at least one color.", call. = FALSE)
  }

  normalize_heatmap_colorramp(palette)
}

normalize_displace_scale <- function(x) {
  if (isTRUE(x)) {
    return(1)
  }

  if (isFALSE(x) || is.null(x)) {
    return(0)
  }

  if (is.numeric(x) && length(x) == 1L && is.finite(x)) {
    return(as.numeric(x))
  }

  stop("`displace` must be TRUE, FALSE, or a finite numeric scalar.", call. = FALSE)
}


# -- AHA 17-segment boundary overlay -----------------------------------


# Internal: 3-vector cross product
.cross3 <- function(a, b) {
  c(a[2L] * b[3L] - a[3L] * b[2L],
    a[3L] * b[1L] - a[1L] * b[3L],
    a[1L] * b[2L] - a[2L] * b[1L])
}

# Internal: generate tube mesh around a polyline path
.tube_mesh <- function(path_mat, radius, n_seg, closed = FALSE) {
  N <- nrow(path_mat)
  if (N < 2L) return(list(vertices = numeric(0), indices = integer(0), n_verts = 0L))

  tangents <- matrix(0, N, 3L)
  for (i in seq_len(N)) {
    if (closed) {
      p_prev <- path_mat[((i - 2L) %% N) + 1L, ]
      p_next <- path_mat[(i %% N) + 1L, ]
    } else {
      p_prev <- if (i > 1L) path_mat[i - 1L, ] else path_mat[i, ]
      p_next <- if (i < N) path_mat[i + 1L, ] else path_mat[i, ]
    }
    tv <- p_next - p_prev
    tl <- sqrt(sum(tv * tv))
    tangents[i, ] <- if (tl > 1e-12) tv / tl else c(0, 0, 1)
  }

  path_center <- colMeans(path_mat)
  normals <- matrix(0, N, 3L)
  for (i in seq_len(N)) {
    outward <- path_mat[i, ] - path_center
    outward <- outward - sum(outward * tangents[i, ]) * tangents[i, ]
    ol <- sqrt(sum(outward * outward))
    if (ol > 1e-12) {
      normals[i, ] <- outward / ol
    } else {
      seed <- if (abs(tangents[i, 1L]) < 0.9) c(1, 0, 0) else c(0, 1, 0)
      nv <- .cross3(tangents[i, ], seed)
      normals[i, ] <- nv / sqrt(sum(nv * nv))
    }
  }

  angles <- seq(0, 2 * pi, length.out = n_seg + 1L)[seq_len(n_seg)]
  cos_a <- cos(angles)
  sin_a <- sin(angles)

  n_verts <- N * n_seg
  verts <- numeric(n_verts * 3L)
  for (i in seq_len(N)) {
    nv <- normals[i, ]
    bv <- .cross3(tangents[i, ], nv)
    base_idx <- (i - 1L) * n_seg * 3L
    for (s in seq_len(n_seg)) {
      offset <- radius * (cos_a[s] * nv + sin_a[s] * bv)
      pt <- path_mat[i, ] + offset
      vi <- base_idx + (s - 1L) * 3L
      verts[vi + 1L] <- pt[1L]
      verts[vi + 2L] <- pt[2L]
      verts[vi + 3L] <- pt[3L]
    }
  }

  n_tube_rings <- if (closed) N else N - 1L
  indices <- integer(n_tube_rings * n_seg * 6L)
  k <- 1L
  for (i in seq_len(n_tube_rings) - 1L) {
    i_next <- if (closed) (i + 1L) %% N else i + 1L
    for (s in seq_len(n_seg) - 1L) {
      s_next <- (s + 1L) %% n_seg
      v00 <- i * n_seg + s
      v01 <- i * n_seg + s_next
      v10 <- i_next * n_seg + s
      v11 <- i_next * n_seg + s_next
      indices[k] <- v00; k <- k + 1L
      indices[k] <- v01; k <- k + 1L
      indices[k] <- v10; k <- k + 1L
      indices[k] <- v01; k <- k + 1L
      indices[k] <- v11; k <- k + 1L
      indices[k] <- v10; k <- k + 1L
    }
  }

  list(vertices = verts, indices = indices, n_verts = n_verts)
}

# Internal: combine multiple tube meshes into one vertex/index buffer
.combine_tubes <- function(tube_list) {
  total_verts <- 0L
  total_idx <- 0L
  for (tb in tube_list) {
    total_verts <- total_verts + length(tb$vertices)
    total_idx <- total_idx + length(tb$indices)
  }
  verts <- numeric(total_verts)
  indices <- integer(total_idx)
  v_off <- 0L
  vi <- 1L
  ii <- 1L
  for (tb in tube_list) {
    nv <- length(tb$vertices)
    ni <- length(tb$indices)
    if (nv > 0L) {
      verts[vi:(vi + nv - 1L)] <- tb$vertices
      vi <- vi + nv
    }
    if (ni > 0L) {
      indices[ii:(ii + ni - 1L)] <- tb$indices + v_off
      ii <- ii + ni
    }
    v_off <- v_off + tb$n_verts
  }
  list(vertices = verts, indices = indices)
}


#' AHA 17-segment boundary overlay for structured LV meshes
#'
#' Draws the boundaries of the AHA 17-segment model on a structured
#' left-ventricle mesh as smooth tubes (default) or wireframe lines.
#'
#' The segment assignment assumes a structured grid with \code{n_long}
#' longitudinal rings and \code{n_circ} circumferential vertices per ring,
#' ordered base-to-apex:
#' \itemize{
#'   \item Rings 0--6 (basal): AHA segments 1--6, \code{n_circ / 6} quads each
#'   \item Rings 7--13 (mid): AHA segments 7--12
#'   \item Rings 14--16 (apical): AHA segments 13--16, \code{n_circ / 4} quads each
#'   \item Rings 17+ (apex cap): AHA segment 17
#' }
#'
#' @param meshes A list of \code{babylon_mesh} objects (one per phase),
#'   all sharing the same \code{n_long x n_circ} structured topology.
#' @param n_long Number of longitudinal rings (default 21).
#' @param n_circ Number of circumferential vertices per ring (default 24).
#' @param color Line/tube color (default white).
#' @param alpha Opacity (default 1).
#' @param name Optional name for the generated mesh object.
#' @param style \code{"tube"} (default) for smooth tube geometry, or
#'   \code{"wireframe"} for exact mesh-edge lines.
#' @param tube_radius Tube radius.  \code{NULL} (default) auto-computes
#'   from average edge length.
#' @param tube_segments Number of vertices around the tube cross-section
#'   (default 6).
#'
#' @return A \code{babylon_mesh} with morph targets that animates in sync
#'   with other morph-sequence objects.
#'
#' @export
aha_segments3d <- function(
  meshes,
  n_long = 21L,
  n_circ = 24L,
  color = "#ffffff",
  alpha = 1,
  name = NULL,
  style = c("tube", "wireframe"),
  tube_radius = NULL,
  tube_segments = 6L
) {
  style <- match.arg(style)
  n_long <- as.integer(n_long)
  n_circ <- as.integer(n_circ)
  n_rings <- n_long - 1L

  if (length(meshes) < 2L) {
    stop("`meshes` must have at least 2 phases.", call. = FALSE)
  }

  # -- Compute boundary paths from structured grid topology --
  ring_rows <- 0L
  if (n_rings > 7L)  ring_rows <- c(ring_rows, 7L)
  if (n_rings > 14L) ring_rows <- c(ring_rows, 14L)
  if (n_rings > 17L) ring_rows <- c(ring_rows, 17L)

  ring_paths <- lapply(ring_rows, function(r) {
    (r * n_circ):(r * n_circ + n_circ - 1L)
  })

  sector_paths <- list()
  basal_w  <- n_circ %/% 6L
  apical_w <- n_circ %/% 4L

  for (s in seq_len(6L) - 1L) {
    j <- s * basal_w
    sector_paths[[length(sector_paths) + 1L]] <-
      seq(0L, min(7L, n_long - 1L)) * n_circ + j
  }
  if (n_rings > 7L) {
    for (s in seq_len(6L) - 1L) {
      j <- s * basal_w
      sector_paths[[length(sector_paths) + 1L]] <-
        seq(7L, min(14L, n_long - 1L)) * n_circ + j
    }
  }
  if (n_rings > 14L) {
    for (s in seq_len(4L) - 1L) {
      j <- s * apical_w
      sector_paths[[length(sector_paths) + 1L]] <-
        seq(14L, min(17L, n_long - 1L)) * n_circ + j
    }
  }

  all_paths <- c(
    lapply(ring_paths, function(p) list(indices = p, closed = TRUE)),
    lapply(sector_paths, function(p) list(indices = p, closed = FALSE))
  )

  if (length(all_paths) == 0L) {
    stop("No AHA segment boundaries found for the given grid dimensions.",
         call. = FALSE)
  }

  # -- Tube style --
  if (style == "tube") {
    if (is.null(tube_radius)) {
      v1 <- as.numeric(meshes[[1L]]$vertices)
      vmat <- matrix(v1, ncol = 3L, byrow = TRUE)
      edge_lengths <- numeric(n_circ)
      for (j in seq_len(n_circ)) {
        j_next <- (j %% n_circ) + 1L
        edge_lengths[j] <- sqrt(sum((vmat[j, ] - vmat[j_next, ])^2))
      }
      tube_radius <- mean(edge_lengths) * 0.04
    }
    tube_segments <- as.integer(max(tube_segments, 3L))

    phase_meshes <- vector("list", length(meshes))
    for (pi in seq_along(meshes)) {
      all_verts <- as.numeric(meshes[[pi]]$vertices)
      vmat <- matrix(all_verts, ncol = 3L, byrow = TRUE)

      tubes <- vector("list", length(all_paths))
      for (ti in seq_along(all_paths)) {
        path_info <- all_paths[[ti]]
        path_mat <- vmat[path_info$indices + 1L, , drop = FALSE]
        tubes[[ti]] <- .tube_mesh(path_mat, tube_radius, tube_segments,
                                  closed = path_info$closed)
      }
      combined <- .combine_tubes(tubes)

      phase_meshes[[pi]] <- structure(
        list(
          type = "mesh3d",
          name = paste0(name %||% "aha-segments", "-phase-", pi),
          vertices = combined$vertices,
          indices = combined$indices
        ),
        class = c("babylon_mesh", "list")
      )
    }

    seq_mesh <- morph_sequence3d(phase_meshes, name = name %||% "aha-segments")
    seq_mesh$color <- color
    seq_mesh$alpha <- alpha
    seq_mesh$unlit <- TRUE
    seq_mesh$renderingGroupId <- 1L
    return(seq_mesh)
  }

  # -- Wireframe style (original) --
  aha_segment <- function(ring, circ) {
    if (ring < 7L) {
      1L + circ %/% (n_circ %/% 6L)
    } else if (ring < 14L) {
      7L + circ %/% (n_circ %/% 6L)
    } else if (ring < 17L) {
      13L + circ %/% (n_circ %/% 4L)
    } else {
      17L
    }
  }

  boundary_edges <- list()
  for (i in seq_len(n_rings) - 1L) {
    for (j in seq_len(n_circ) - 1L) {
      seg <- aha_segment(i, j)
      j_next <- (j + 1L) %% n_circ
      seg_right <- aha_segment(i, j_next)
      if (seg != seg_right) {
        boundary_edges[[length(boundary_edges) + 1L]] <-
          c(i * n_circ + j_next, (i + 1L) * n_circ + j_next)
      }
      if (i < n_rings - 1L) {
        seg_below <- aha_segment(i + 1L, j)
        if (seg != seg_below) {
          boundary_edges[[length(boundary_edges) + 1L]] <-
            c((i + 1L) * n_circ + j, (i + 1L) * n_circ + j_next)
        }
      }
    }
  }

  n_edges <- length(boundary_edges)
  if (n_edges == 0L) {
    stop("No AHA segment boundaries found.", call. = FALSE)
  }
  edge_mat <- do.call(rbind, boundary_edges)

  seg_indices <- integer(n_edges * 3L)
  for (ei in seq_len(n_edges)) {
    base <- (ei - 1L) * 3L
    idx0 <- (ei - 1L) * 2L
    seg_indices[base + 1L] <- idx0
    seg_indices[base + 2L] <- idx0 + 1L
    seg_indices[base + 3L] <- idx0
  }

  phase_meshes <- vector("list", length(meshes))
  for (pi in seq_along(meshes)) {
    all_verts <- as.numeric(meshes[[pi]]$vertices)
    seg_verts <- numeric(n_edges * 6L)
    for (ei in seq_len(n_edges)) {
      v0 <- edge_mat[ei, 1L]
      v1 <- edge_mat[ei, 2L]
      si <- (ei - 1L) * 6L
      seg_verts[si + 1L] <- all_verts[v0 * 3L + 1L]
      seg_verts[si + 2L] <- all_verts[v0 * 3L + 2L]
      seg_verts[si + 3L] <- all_verts[v0 * 3L + 3L]
      seg_verts[si + 4L] <- all_verts[v1 * 3L + 1L]
      seg_verts[si + 5L] <- all_verts[v1 * 3L + 2L]
      seg_verts[si + 6L] <- all_verts[v1 * 3L + 3L]
    }
    phase_meshes[[pi]] <- structure(
      list(
        type = "mesh3d",
        name = paste0(name %||% "aha-segments", "-phase-", pi),
        vertices = seg_verts,
        indices = as.integer(seg_indices)
      ),
      class = c("babylon_mesh", "list")
    )
  }

  seq_mesh <- morph_sequence3d(phase_meshes, name = name %||% "aha-segments")
  seq_mesh$wireframe <- TRUE
  seq_mesh$color <- color
  seq_mesh$alpha <- alpha
  seq_mesh$zOffset <- -4
  seq_mesh
}


# -- displacement_heatmap3d ------------------------------------------


#' Animated displacement heatmap for multi-phase meshes
#'
#' Builds an animated morph-sequence mesh that colors each vertex by the
#' displacement between matched \code{reference_meshes} and
#' \code{target_meshes} across ordered phases.  Designed for visualizing
#' per-phase deformation (e.g. cardiac cycle, growth series, loading steps).
#'
#' @param reference_meshes A list of \code{mesh3d} or \code{babylon_mesh}
#'   objects (one per phase).  The geometry of these meshes is rendered.
#' @param target_meshes A list of \code{mesh3d} or \code{babylon_mesh}
#'   objects with matching topology (one per phase).  Displacement is
#'   \code{target[i] - reference[i]}.
#' @param name Optional name prefix for the scene objects.
#' @param colorramp Color ramp.  Default blue-white-red for signed modes,
#'   suitable for inward/outward visualization.
#' @param limits Two-element numeric clamp range, or \code{NULL} to
#'   auto-compute.  Signed modes default to symmetric \code{(-p95, +p95)};
#'   unsigned defaults to \code{(0, p95)}.
#' @param alpha Surface opacity (0 = invisible, 1 = opaque).
#' @param wireframe Logical; render the surface as wireframe.
#' @param displace Show displacement vectors: \code{TRUE} = scale 1,
#'   numeric = custom scale, \code{FALSE} = off.  Use \code{alpha = 0}
#'   with \code{displace = TRUE} to show only vectors.
#' @param signed Controls how displacement is projected.
#'   \describe{
#'     \item{\code{FALSE}}{Unsigned magnitude (default).}
#'     \item{\code{TRUE} or \code{"normal"}}{Signed projection onto
#'       outward-facing surface normals.  Works for any closed mesh.}
#'     \item{\code{"radial"}}{Signed projection perpendicular to the
#'       PCA-estimated long axis.  Ideal for tube-like structures
#'       (cardiac walls, vessels, bone shafts).}
#'     \item{\code{"longitudinal"}}{Signed projection along the PCA
#'       long axis.}
#'     \item{\code{"circumferential"}}{Signed projection tangent to
#'       the circular cross-section (perpendicular to both radial and
#'       longitudinal).}
#'     \item{\code{"max_principal"}}{Maximum principal strain (epsilon_1)
#'       from the Green-Lagrange strain tensor.  Positive = stretching.}
#'     \item{\code{"min_principal"}}{Minimum principal strain (epsilon_2).
#'       Negative = compression.}
#'     \item{\code{"areal"}}{Areal strain: fractional surface area change
#'       per triangle (\code{det(F) - 1}).  Positive = local expansion,
#'       negative = local contraction.  Vectors point along mesh normals
#'       scaled by the areal strain value.}
#'   }
#'
#'   When \code{displace} is enabled and a directional signed mode is active,
#'   the displacement vectors are projected onto the visualized direction
#'   so that vector length matches the heatmap color.
#'
#' @return A \code{babylon_mesh} (surface only) or a list of meshes
#'   (surface + vectors when \code{displace} is used).
#'
#' @export
displacement_heatmap3d <- function(
  reference_meshes,
  target_meshes,
  name = NULL,
  colorramp = c("#1d4ed8", "#f8fafc", "#b91c1c"),
  limits = NULL,
  alpha = 1,
  wireframe = FALSE,
  displace = FALSE,
  signed = FALSE,
  legend_orientation = c("horizontal", "vertical"),
  legend_position = "topright"
) {
  legend_orientation <- match.arg(legend_orientation)
  # -- Resolve signed mode --
  signed_modes <- c("normal", "radial", "longitudinal", "circumferential",
                     "max_principal", "min_principal", "areal")
  if (isTRUE(signed)) {
    signed_mode <- "normal"
  } else if (is.character(signed)) {
    signed_mode <- tolower(signed)
    if (!signed_mode %in% signed_modes) {
      stop(sprintf(
        "`signed` must be TRUE, FALSE, or one of: %s",
        paste0('"', signed_modes, '"', collapse = ", ")
      ), call. = FALSE)
    }
  } else {
    signed_mode <- NULL
  }
  is_signed <- !is.null(signed_mode)

  # -- Validate inputs --
  n_phases <- length(reference_meshes)
  if (length(target_meshes) != n_phases) {
    stop("`reference_meshes` and `target_meshes` must have the same length.", call. = FALSE)
  }
  if (n_phases < 2L) {
    stop("Need at least 2 phases for an animated heatmap.", call. = FALSE)
  }

  # -- Normalize meshes --
  refs <- lapply(reference_meshes, normalize_meshdist_mesh, arg = "reference_meshes")
  tgts <- lapply(target_meshes, normalize_meshdist_mesh, arg = "target_meshes")

  n_verts_flat <- length(refs[[1]]$vertices)
  n_pts <- n_verts_flat %/% 3L

  # -- Per-phase displacement & signed projection --
  displacements <- vector("list", n_phases)
  all_magnitudes <- numeric(0)
  signed_normals <- vector("list", n_phases)
  all_signed <- numeric(0)
  proj_dirs_per_phase <- vector("list", n_phases)
  is_principal <- !is.null(signed_mode) && signed_mode %in% c("max_principal", "min_principal", "areal")

  for (i in seq_len(n_phases)) {
    ref_v <- as.numeric(refs[[i]]$vertices)
    tgt_v <- as.numeric(tgts[[i]]$vertices)
    disp <- tgt_v - ref_v
    displacements[[i]] <- disp

    mags <- sqrt(disp[seq(1, n_verts_flat, 3)]^2 +
                 disp[seq(2, n_verts_flat, 3)]^2 +
                 disp[seq(3, n_verts_flat, 3)]^2)
    all_magnitudes <- c(all_magnitudes, mags)

    if (is_signed) {
      disp_mat <- matrix(disp, ncol = 3L, byrow = TRUE)
      verts_mat <- matrix(ref_v, ncol = 3L, byrow = TRUE)

      if (is_principal) {
        # Principal / areal strain from Green-Lagrange tensor
        tgt_mat <- matrix(tgt_v, ncol = 3L, byrow = TRUE)
        face_idx <- matrix(as.integer(refs[[i]]$indices) + 1L, nrow = 3L)
        signed_proj <- compute_principal_strains(
          verts_mat, tgt_mat, face_idx, signed_mode
        )
        if (signed_mode == "areal") {
          # Vectors along mesh normals, scaled by areal strain
          proj_dirs_per_phase[[i]] <- vertex_normals_from_mesh(refs[[i]])
        } else {
          proj_dirs_per_phase[i] <- list(NULL)
        }
      } else if (signed_mode == "normal") {
        proj_dirs <- vertex_normals_from_mesh(refs[[i]])
        signed_proj <- rowSums(disp_mat * proj_dirs)
        proj_dirs_per_phase[[i]] <- proj_dirs
      } else {
        proj_dirs <- compute_projection_dirs(verts_mat, signed_mode)
        signed_proj <- rowSums(disp_mat * proj_dirs)
        proj_dirs_per_phase[[i]] <- proj_dirs
      }

      all_signed <- c(all_signed, signed_proj)

      # Encode in normal channel as (s, 0, 0) per vertex
      nrm <- numeric(n_verts_flat)
      nrm[seq(1, n_verts_flat, 3)] <- signed_proj
      signed_normals[[i]] <- nrm
    }
  }

  # -- Auto-compute limits --
  if (is.null(limits)) {
    if (is_signed) {
      diff_max <- max(stats::quantile(abs(all_signed), 0.95), 1e-6)
      limits <- c(-diff_max, diff_max)
    } else {
      diff_max <- max(stats::quantile(all_magnitudes, 0.95), 1e-6)
      limits <- c(0, diff_max)
    }
  }

  # -- Build morph sequence --
  phase_meshes <- lapply(seq_len(n_phases), function(i) {
    m <- refs[[i]]
    m$name <- paste0(name %||% "heatmap", "-phase-", i)
    m
  })

  if (is_signed) {
    normals_data <- signed_normals
  } else {
    # Pre-compute per-vertex magnitude and encode as (mag, 0, 0) so that
    # morph-sequence interpolation lerps the scalar directly, matching the
    # vector overlay encoding. Storing the full displacement vector and
    # computing length() in the shader gives different mid-frame colors
    # because |lerp(vecA, vecB, t)| != lerp(|vecA|, |vecB|, t).
    normals_data <- lapply(displacements, function(disp) {
      n_flat <- length(disp)
      nrm <- numeric(n_flat)
      nrm[seq(1L, n_flat, 3L)] <- sqrt(
        disp[seq(1L, n_flat, 3L)]^2 +
        disp[seq(2L, n_flat, 3L)]^2 +
        disp[seq(3L, n_flat, 3L)]^2
      )
      nrm
    })
  }

  seq_mesh <- morph_sequence3d(
    phase_meshes,
    name = name %||% "heatmap",
    normals_per_phase = normals_data
  )

  # -- Apply shader material --
  normalized_ramp <- normalize_heatmap_colorramp(colorramp)
  seq_mesh$material <- shader_material3d(
    name = "displacementHeatmap",
    vertex = displacement_heatmap_vertex_shader(signed = is_signed),
    fragment = displacement_heatmap_fragment_shader(),
    attributes = c("position", "normal"),
    uniforms = list(
      diffMin = limits[1],
      diffMax = limits[2],
      alpha = alpha,
      useLighting = 0
    ),
    textures = list(
      colorRamp = list(
        type = "gradient",
        colors = unname(normalized_ramp),
        width = 256L,
        height = 1L
      )
    ),
    alpha = alpha,
    backface_culling = FALSE
  )

  if (isTRUE(wireframe)) {
    seq_mesh$wireframe <- TRUE
  }

  # Legend metadata
  label <- if (!is.null(signed_mode) && signed_mode == "areal") {
    "Areal strain"
  } else if (is_principal) {
    paste0("Strain (", sub("_", " ", signed_mode), ")")
  } else if (is_signed) {
    paste0("Displacement (", signed_mode, ")")
  } else {
    "Displacement"
  }
  seq_mesh$heatmap_legend <- list(
    title = label,
    colorramp = unname(normalized_ramp),
    diff_min = limits[1],
    diff_max = limits[2],
    orientation = legend_orientation,
    position = legend_position
  )

  # -- Displacement vectors overlay --
  displace_scale <- normalize_displace_scale(displace)

  if (displace_scale > 0) {
    # Degenerate-triangle indices (0-based)
    seg_indices <- integer(n_pts * 3L)
    for (vi in seq_len(n_pts)) {
      idx0 <- (vi - 1L) * 2L
      base <- (vi - 1L) * 3L
      seg_indices[base + 1L] <- idx0
      seg_indices[base + 2L] <- idx0 + 1L
      seg_indices[base + 3L] <- idx0
    }

    seg_phase_meshes <- vector("list", n_phases)
    vec_normals_per_phase <- vector("list", n_phases)

    for (phase_i in seq_len(n_phases)) {
      ref_v <- as.numeric(refs[[phase_i]]$vertices)
      disp_v <- displacements[[phase_i]]

      # For directional signed modes, project vectors onto the
      # visualized direction so length matches heatmap color.
      phase_proj <- proj_dirs_per_phase[[phase_i]]
      if (is_signed && !is.null(phase_proj)) {
        if (is_principal) {
          # Strain modes: scale normals by the strain scalar directly
          strain_scalar <- signed_normals[[phase_i]][seq(1, n_verts_flat, 3)]
          projected_disp <- as.numeric(t(phase_proj * strain_scalar))
        } else {
          # Displacement modes: project displacement onto direction
          disp_mat <- matrix(disp_v, ncol = 3L, byrow = TRUE)
          proj_scalar <- rowSums(disp_mat * phase_proj)
          projected_disp <- as.numeric(t(phase_proj * proj_scalar))
        }
        displaced <- ref_v + projected_disp * displace_scale
      } else {
        displaced <- ref_v + disp_v * displace_scale
      }

      # Per-vertex scalar
      if (is_signed && length(signed_normals[[phase_i]])) {
        phase_vals <- signed_normals[[phase_i]][seq(1, n_verts_flat, 3)]
      } else {
        phase_vals <- sqrt(disp_v[seq(1, n_verts_flat, 3)]^2 +
                          disp_v[seq(2, n_verts_flat, 3)]^2 +
                          disp_v[seq(3, n_verts_flat, 3)]^2)
      }

      # Interleave: start, end for each segment
      seg_verts <- numeric(n_pts * 6L)
      seg_nrms <- numeric(n_pts * 6L)
      for (vi in seq_len(n_pts)) {
        bi <- (vi - 1L) * 3L
        si <- (vi - 1L) * 6L
        seg_verts[si + 1L] <- ref_v[bi + 1L]
        seg_verts[si + 2L] <- ref_v[bi + 2L]
        seg_verts[si + 3L] <- ref_v[bi + 3L]
        seg_verts[si + 4L] <- displaced[bi + 1L]
        seg_verts[si + 5L] <- displaced[bi + 2L]
        seg_verts[si + 6L] <- displaced[bi + 3L]
        val <- phase_vals[vi]
        seg_nrms[si + 1L] <- val
        seg_nrms[si + 4L] <- val
      }

      seg_phase_meshes[[phase_i]] <- structure(
        list(
          type = "mesh3d",
          name = paste0(name %||% "heatmap", "-vectors-", phase_i),
          vertices = seg_verts,
          indices = as.integer(seg_indices)
        ),
        class = c("babylon_mesh", "list")
      )
      vec_normals_per_phase[[phase_i]] <- seg_nrms
    }

    vec_seq <- morph_sequence3d(
      seg_phase_meshes,
      name = paste0(name %||% "heatmap", "-vectors"),
      normals_per_phase = vec_normals_per_phase
    )
    vec_seq$wireframe <- TRUE

    vec_shader <- shader_material3d(
      name = "vectorHeatmap",
      vertex = displacement_heatmap_vertex_shader(signed = is_signed),
      fragment = displacement_heatmap_fragment_shader(),
      attributes = c("position", "normal"),
      uniforms = list(
        diffMin = limits[1],
        diffMax = limits[2],
        alpha = 1,
        useLighting = 0
      ),
      textures = list(
        colorRamp = list(
          type = "gradient",
          colors = unname(normalized_ramp),
          width = 256L,
          height = 1L
        )
      ),
      alpha = 1,
      backface_culling = FALSE
    )
    vec_shader$wireframe <- TRUE
    vec_seq$material <- vec_shader

    if (alpha <= 0) {
      return(list(vec_seq))
    }
    return(list(seq_mesh, vec_seq))
  }

  seq_mesh
}


#' Compute per-vertex projection directions for cylindrical decomposition
#'
#' Uses PCA to find the mesh long axis, then computes per-vertex radial,
#' longitudinal, or circumferential directions.
#'
#' @param verts_mat An \code{n x 3} matrix of vertex positions.
#' @param mode One of \code{"radial"}, \code{"longitudinal"}, or
#'   \code{"circumferential"}.
#'
#' @return An \code{n x 3} matrix of unit direction vectors.
#'
#' @keywords internal
compute_projection_dirs <- function(verts_mat, mode) {
  centroid <- colMeans(verts_mat)
  centered <- sweep(verts_mat, 2L, centroid)
  cov_mat <- crossprod(centered)
  eig <- eigen(cov_mat, symmetric = TRUE)
  # Largest eigenvalue first for eigen() (unlike numpy eigh which is ascending)
  long_axis <- eig$vectors[, 1L]

  if (mode == "longitudinal") {
    return(matrix(rep(long_axis, each = nrow(verts_mat)),
                  ncol = 3L, byrow = FALSE))
  }

  # Radial: perpendicular to long axis
  proj_on_axis <- outer(as.numeric(centered %*% long_axis), long_axis)
  radial <- centered - proj_on_axis
  radial_norms <- sqrt(rowSums(radial^2))
  radial_norms <- pmax(radial_norms, 1e-12)
  radial_dirs <- radial / radial_norms

  if (mode == "radial") {
    return(radial_dirs)
  }

  if (mode == "circumferential") {
    # cross(long_axis, radial_dir) per row
    circ <- cbind(
      long_axis[2] * radial_dirs[, 3] - long_axis[3] * radial_dirs[, 2],
      long_axis[3] * radial_dirs[, 1] - long_axis[1] * radial_dirs[, 3],
      long_axis[1] * radial_dirs[, 2] - long_axis[2] * radial_dirs[, 1]
    )
    circ_norms <- sqrt(rowSums(circ^2))
    circ_norms <- pmax(circ_norms, 1e-12)
    return(circ / circ_norms)
  }

  stop(sprintf("Unknown projection mode '%s'.", mode), call. = FALSE)
}


#' Compute per-vertex principal strains from surface deformation
#'
#' For each triangle, computes the 2D deformation gradient F in the local
#' tangent plane, then the Green-Lagrange strain tensor E = 0.5*(F^T F - I).
#' The eigenvalues of E are the principal strains.  Per-face values are
#' mapped to vertices via area-weighted averaging.
#'
#' @param ref_verts An \code{n x 3} matrix of reference vertex positions.
#' @param tgt_verts An \code{n x 3} matrix of deformed vertex positions.
#' @param face_indices A 3-row matrix of 1-based face indices (as from
#'   \code{matrix(indices + 1L, nrow = 3L)}).
#' @param mode One of \code{"max_principal"}, \code{"min_principal"}, or
#'   \code{"areal"}.
#'
#' @return A numeric vector of length \code{n} with per-vertex strain values.
#'
#' @keywords internal
compute_principal_strains <- function(ref_verts, tgt_verts, face_indices, mode) {
  n_verts <- nrow(ref_verts)
  n_faces <- ncol(face_indices)

  face_vals <- numeric(n_faces)
  face_areas <- numeric(n_faces)

  for (fi in seq_len(n_faces)) {
    i0 <- face_indices[1L, fi]
    i1 <- face_indices[2L, fi]
    i2 <- face_indices[3L, fi]

    # Reference edges
    e1_ref <- ref_verts[i1, ] - ref_verts[i0, ]
    e2_ref <- ref_verts[i2, ] - ref_verts[i0, ]

    # Deformed edges
    e1_def <- tgt_verts[i1, ] - tgt_verts[i0, ]
    e2_def <- tgt_verts[i2, ] - tgt_verts[i0, ]

    # Local 2D basis from reference triangle (Gram-Schmidt)
    t1 <- e1_ref
    t1_len <- sqrt(sum(t1^2))
    if (t1_len < 1e-15) next
    t1 <- t1 / t1_len

    t2 <- e2_ref - sum(e2_ref * t1) * t1
    t2_len <- sqrt(sum(t2^2))
    if (t2_len < 1e-15) next
    t2 <- t2 / t2_len

    # Triangle area for weighting
    cr <- cross_product3d(e1_ref, e2_ref)
    face_areas[fi] <- 0.5 * sqrt(sum(cr^2))

    # Project edges into local 2D coordinates
    R_mat <- matrix(c(
      sum(e1_ref * t1), sum(e1_ref * t2),
      sum(e2_ref * t1), sum(e2_ref * t2)
    ), nrow = 2L, ncol = 2L)

    D_mat <- matrix(c(
      sum(e1_def * t1), sum(e1_def * t2),
      sum(e2_def * t1), sum(e2_def * t2)
    ), nrow = 2L, ncol = 2L)

    # Deformation gradient F = D %*% R^{-1}
    det_R <- R_mat[1, 1] * R_mat[2, 2] - R_mat[1, 2] * R_mat[2, 1]
    if (abs(det_R) < 1e-15) next
    det_R_def <- D_mat[1, 1] * D_mat[2, 2] - D_mat[1, 2] * D_mat[2, 1]
    R_inv <- matrix(c(
      R_mat[2, 2], -R_mat[2, 1],
      -R_mat[1, 2], R_mat[1, 1]
    ), nrow = 2L, ncol = 2L) / det_R

    F_mat <- D_mat %*% R_inv

    # Green-Lagrange strain: E = 0.5 * (F^T F - I)
    E_mat <- 0.5 * (crossprod(F_mat) - diag(2L))

    if (mode == "areal") {
      # Areal strain: det(F) - 1 (fractional area change)
      face_vals[fi] <- det_R_def / det_R - 1
    } else {
      # Eigenvalues of 2x2 symmetric matrix
      eigvals <- eigen(E_mat, symmetric = TRUE, only.values = TRUE)$values
      # eigen() returns descending: eigvals[1] = max, eigvals[2] = min
      if (mode == "max_principal") {
        face_vals[fi] <- eigvals[1]
      } else {
        face_vals[fi] <- eigvals[2]
      }
    }
  }

  # Area-weighted average to vertices
  vert_vals <- numeric(n_verts)
  vert_weights <- numeric(n_verts)

  for (fi in seq_len(n_faces)) {
    w <- face_areas[fi]
    if (w < 1e-15) next
    for (vi in face_indices[, fi]) {
      vert_vals[vi] <- vert_vals[vi] + face_vals[fi] * w
      vert_weights[vi] <- vert_weights[vi] + w
    }
  }

  mask <- vert_weights > 1e-15
  vert_vals[mask] <- vert_vals[mask] / vert_weights[mask]

  vert_vals
}


# -- Displacement heatmap shaders --

displacement_heatmap_vertex_shader <- function(signed = FALSE) {
  heatmap_vertex_shader()
}

displacement_heatmap_fragment_shader <- function() {
  heatmap_fragment_shader()
}

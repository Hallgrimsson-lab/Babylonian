#' Plot 3D objects with BabylonJS
#'
#' This generic mirrors the feel of `rgl::plot3d()` while dispatching to
#' Babylonian renderers.
#'
#' @param x A supported 3D object.
#' @param add Whether to add the object to the current Babylonian scene. Use
#'   `add = FALSE` to start a fresh scene.
#' @param ... Additional arguments passed to methods.
#'
#' @export
plot3d <- function(x, add = FALSE, ...) {
  UseMethod("plot3d")
}

#' @export
plot3d.default <- function(x, add = FALSE, ...) {
  stop("No `plot3d()` method is available for objects of class ", paste(class(x), collapse = "/"), ".", call. = FALSE)
}

#' Plot a 3-column matrix as 3D points
#'
#' @param x A numeric matrix with three columns.
#' @param add Whether to add the point cloud to an existing widget
#'   specification. If `FALSE`, a new widget is returned.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#' @param color Point color, or a vector of colors with one entry per row.
#' @param size Billboard point size. Interpreted according to `size_mode`.
#'   `NULL` (default) auto-sizes from the scene bounds.
#' @param alpha Point opacity.
#' @param size_mode How `size` is interpreted. `"world"` (default) treats it as
#'   an absolute length in scene units; `"relative"` as a fraction of the point
#'   cloud's own radius.
#' @param ... Reserved for future `rgl`-style parameters.
#'
#' @export
plot3d.matrix <- function(
  x,
  add = FALSE,
  axes = TRUE,
  nticks = 5,
  color = "black",
  size = NULL,
  alpha = 1,
  size_mode = c("world", "relative"),
  ...
) {
  points <- as_babylon_points(
    x,
    color = color,
    size = size,
    alpha = alpha,
    size_mode = size_mode
  )
  append_current_scene(points, add = add, axes = axes, nticks = nticks)
}

#' Plot a Babylon mesh using rgl-like conventions
#'
#' @param x A `babylon_mesh` object.
#' @param add Whether to add the mesh to an existing widget specification. If
#'   `FALSE`, a new widget is returned.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#' @param ... Additional graphical parameters. Recognized values include
#'   `color`, `alpha`, `specularity`, `position`, `rotation`, `scaling`,
#'   `name`, and `wireframe`.
#'
#' @export
plot3d.babylon_mesh <- function(x, add = FALSE, axes = TRUE, nticks = 5, specularity = "black", ...) {
  args <- list(...)
  if (!is.null(specularity) && is.null(args$specularity)) {
    args$specularity <- specularity
  }
  x <- modify_babylon_mesh(x, args)
  append_current_scene(x, add = add, axes = axes, nticks = nticks)
}

modify_babylon_asset <- function(x, args) {
  allowed <- c("position", "rotation", "scaling", "name", "material", "preserve_materials")

  for (nm in intersect(names(args), allowed)) {
    value <- args[[nm]]
    if (nm == "material") {
      value <- normalize_material3d(value)
    } else if (nm == "preserve_materials") {
      value <- isTRUE(value)
    }
    x[[nm]] <- value
  }

  structure(x, class = class(x))
}

#' Plot a Babylon imported asset using rgl-like conventions
#'
#' @param x A `babylon_asset` object created by [import_model3d()].
#' @param add Whether to add the asset to an existing widget specification. If
#'   `FALSE`, a new widget is returned.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#' @param ... Additional graphical parameters. Recognized values include
#'   `position`, `rotation`, `scaling`, `name`, `material`, and
#'   `preserve_materials`.
#'
#' @export
plot3d.babylon_asset <- function(x, add = FALSE, axes = TRUE, nticks = 5, ...) {
  x <- modify_babylon_asset(normalize_model3d_asset(x), list(...))
  append_current_scene(x, add = add, axes = axes, nticks = nticks)
}

#' Plot a `mesh3d` object with BabylonJS
#'
#' @param x A `mesh3d` object, such as a mesh imported through Morpho.
#' @param add Whether to add the mesh to an existing widget specification. If
#'   `FALSE`, a new widget is returned.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#' @param ... Additional graphical parameters forwarded to
#'   [as_babylon_mesh()] and the Babylon mesh renderer.
#'
#' @export
plot3d.mesh3d <- function(x, add = FALSE, axes = TRUE, nticks = 5, ...) {
  mesh <- do.call(as_babylon_mesh, c(list(x = x), list(...)))
  plot3d.babylon_mesh(mesh, add = add, axes = axes, nticks = nticks)
}

#' @export
plot.babylon_mesh <- function(x, add = FALSE, axes = TRUE, nticks = 5, ...) {
  plot3d.babylon_mesh(x, add = add, axes = axes, nticks = nticks, ...)
}

#' @export
plot.babylon_asset <- function(x, add = FALSE, axes = TRUE, nticks = 5, ...) {
  plot3d.babylon_asset(x, add = add, axes = axes, nticks = nticks, ...)
}

#' @export
plot3d.babylon_image_stack <- function(x, add = FALSE, axes = TRUE, nticks = 5, ...) {
  append_current_scene(x, add = add, axes = axes, nticks = nticks)
}

# Element sizing ------------------------------------------------------------
# `size_mode = "world"` (the default) treats radius/size/width as absolute
# lengths in scene units, so elements keep a fixed size regardless of how many
# points are plotted or how tightly they cluster.
#
# `size_mode = "relative"` restores the legacy behaviour, where the value is a
# fraction of the plotted point cloud's own radius. That is what made spheres
# shrink as points bunched together, and made a single point collapse to a
# hardcoded fallback scale.
normalize_size_mode <- function(size_mode) {
  match.arg(size_mode, c("world", "relative"))
}

# Sizes are optional: `NULL` means "auto", resolved in the browser against the
# whole scene's bounds rather than the individual primitive's point spread.
normalize_element_size <- function(value, arg) {
  if (is.null(value)) {
    return(NULL)
  }

  value <- as.numeric(value[[1]])
  if (!is.finite(value) || value <= 0) {
    stop("`", arg, "` must be a single positive number, or NULL to auto-size.", call. = FALSE)
  }

  value
}

#' Convert a 3-column matrix into a Babylonian point-cloud specification
#'
#' @param x A numeric matrix with three columns.
#' @param color Point color, or a vector of colors with one entry per row.
#' @param size Billboard point size. Interpreted according to `size_mode`.
#'   `NULL` (default) auto-sizes from the scene bounds.
#' @param alpha Point opacity.
#' @param size_mode How `size` is interpreted. `"world"` (default) treats it as
#'   an absolute length in scene units, so points stay a fixed size no matter
#'   how many are plotted. `"relative"` treats it as a fraction of the point
#'   cloud's own radius (the pre-0.2 behaviour).
#'
#' @export
as_babylon_points <- function(x, color = "black", size = NULL, alpha = 1,
                              size_mode = c("world", "relative")) {
  size_mode <- normalize_size_mode(size_mode)
  x <- validate_xyz_matrix(x)
  color <- normalize_point_colors(color, nrow(x))

  structure(
    list(
      type = "points3d",
      points = unname(x),
      color = color,
      size = normalize_element_size(size, "size"),
      size_mode = size_mode,
      alpha = alpha
    ),
    class = c("babylon_points", "list")
  )
}

#' Render billboarded 3D points
#'
#' @param x,y,z Point coordinates.
#' @param color Point color, or a vector of colors with one entry per point.
#' @param size Billboard point size. Interpreted according to `size_mode`.
#'   `NULL` (default) auto-sizes from the scene bounds.
#' @param alpha Point opacity.
#' @param size_mode How `size` is interpreted. `"world"` (default) treats it as
#'   an absolute length in scene units, so a single point renders at the same
#'   size as one point among hundreds. `"relative"` treats it as a fraction of
#'   the point cloud's own radius (the pre-0.2 behaviour).
#' @param add Whether to add the object to the current Babylonian scene. Use
#'   `add = FALSE` to start a fresh scene.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#'
#' @export
points3d <- function(
  x,
  y = NULL,
  z = NULL,
  color = "black",
  size = NULL,
  alpha = 1,
  size_mode = c("world", "relative"),
  add = TRUE,
  axes = TRUE,
  nticks = 5
) {
  base <- resolve_scene_base(x)
  if (!is.null(base)) {
    if (is.null(y) || !is.null(z)) {
      stop("When using `points3d()` in a pipe, supply the points as a single 3-column matrix via the next argument.", call. = FALSE)
    }
    x <- y
    y <- NULL
  }
  points <- as_babylon_points(
    xyz_matrix(x, y, z),
    color = color,
    size = size,
    alpha = alpha,
    size_mode = size_mode
  )
  append_scene_objects(list(points), add = add, axes = axes, nticks = nticks, base = base)
}

# Babylon spheres read larger than rgl spheres for the same nominal radius, so
# keep a small compatibility factor here to better match rgl expectations.
rgl_sphere_radius_factor <- function() {
  1 / 12
}

#' Render a 3D scatterplot with spheres
#'
#' @param x,y,z Point coordinates.
#' @param radius Sphere radius. Interpreted according to `size_mode`. `NULL`
#'   (default) auto-sizes from the scene bounds.
#' @param color Sphere color, or a vector of colors with one entry per point.
#' @param alpha Sphere opacity.
#' @param specularity Optional sphere specularity.
#' @param size_mode How `radius` is interpreted. `"world"` (default) treats it
#'   as an absolute radius in scene units, so spheres keep a fixed size whether
#'   you plot one point or hundreds, and whether they are tightly clustered or
#'   spread apart. `"relative"` treats it as a fraction of the point cloud's own
#'   radius and applies a small `rgl::spheres3d()` compatibility factor (the
#'   pre-0.2 behaviour).
#' @param add Whether to add the object to the current Babylonian scene. Use
#'   `add = FALSE` to start a fresh scene.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#'
#' @export
spheres3d <- function(
  x,
  y = NULL,
  z = NULL,
  radius = NULL,
  color = "gray40",
  alpha = 1,
  specularity = "black",
  size_mode = c("world", "relative"),
  add = TRUE,
  axes = TRUE,
  nticks = 5
) {
  size_mode <- normalize_size_mode(size_mode)
  base <- resolve_scene_base(x)
  if (!is.null(base)) {
    if (is.null(y) || !is.null(z)) {
      stop("When using `spheres3d()` in a pipe, supply the point coordinates as a single 3-column matrix via the next argument.", call. = FALSE)
    }
    x <- y
    y <- NULL
  }
  points <- xyz_matrix(x, y, z)
  color <- normalize_point_colors(color, nrow(points))
  radius <- normalize_element_size(radius, "radius")
  if (identical(size_mode, "relative") && !is.null(radius)) {
    radius <- radius * rgl_sphere_radius_factor()
  }

  spheres <- list(
    type = "spheres3d",
    points = unname(points),
    radius = radius,
    size_mode = size_mode,
    color = color,
    alpha = alpha,
    specularity = normalize_babylon_specularity(specularity)
  )

  append_scene_objects(list(spheres), add = add, axes = axes, nticks = nticks, base = base)
}

#' Render connected 3D line segments
#'
#' Consecutive point pairs define each segment, so rows 1-2, 3-4, and so on are
#' rendered as independent line segments.
#'
#' @param x,y,z Segment endpoint coordinates.
#' @param color Segment color.
#' @param alpha Reserved for future transparency support.
#' @param width Segment thickness. `NULL` (default) draws thin screen-space
#'   lines. A number draws tubes, interpreted according to `size_mode`.
#' @param size_mode How `width` is interpreted. `"world"` (default) treats it as
#'   an absolute tube radius in scene units, so thickness no longer depends on
#'   how long the segments are. `"relative"` restores the pre-0.2 behaviour,
#'   where `width > 1` scales against the scene radius.
#' @param add Whether to add the object to the current Babylonian scene. Use
#'   `add = FALSE` to start a fresh scene.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#'
#' @export
segments3d <- function(
  x,
  y = NULL,
  z = NULL,
  color = "black",
  alpha = 1,
  width = NULL,
  size_mode = c("world", "relative"),
  add = TRUE,
  axes = TRUE,
  nticks = 5
) {
  size_mode <- normalize_size_mode(size_mode)
  base <- resolve_scene_base(x)
  if (!is.null(base)) {
    if (is.null(y) || !is.null(z)) {
      stop("When using `segments3d()` in a pipe, supply the segment points as a single 3-column matrix via the next argument.", call. = FALSE)
    }
    x <- y
    y <- NULL
  }
  points <- xyz_matrix(x, y, z)

  if (nrow(points) %% 2L != 0L) {
    stop("`segments3d()` requires an even number of points; segments are drawn from row pairs.", call. = FALSE)
  }

  segments <- structure(
    list(
      type = "segments3d",
      points = unname(points),
      color = normalize_segment_colors(color, nrow(points) / 2L),
      alpha = alpha,
      width = normalize_element_size(width, "width"),
      size_mode = size_mode
    ),
    class = c("babylon_segments", "list")
  )

  append_scene_objects(list(segments), add = add, axes = axes, nticks = nticks, base = base)
}

#' Render connected 3D lines
#'
#' Consecutive points are connected into a single polyline, mirroring the feel
#' of `rgl::lines3d()`.
#'
#' @param x,y,z Line coordinates.
#' @param color Line color.
#' @param alpha Reserved for future transparency support.
#' @param width Line thickness. `NULL` (default) draws a thin screen-space line.
#'   A number draws a tube, interpreted according to `size_mode`.
#' @param size_mode How `width` is interpreted. `"world"` (default) treats it as
#'   an absolute tube radius in scene units, so thickness no longer depends on
#'   the length of the line. `"relative"` restores the pre-0.2 behaviour, where
#'   `width > 1` scales against the scene radius.
#' @param add Whether to add the object to the current Babylonian scene. Use
#'   `add = FALSE` to start a fresh scene.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#'
#' @export
lines3d <- function(
  x,
  y = NULL,
  z = NULL,
  color = "black",
  alpha = 1,
  width = NULL,
  size_mode = c("world", "relative"),
  add = TRUE,
  axes = TRUE,
  nticks = 5
) {
  size_mode <- normalize_size_mode(size_mode)
  base <- resolve_scene_base(x)
  if (!is.null(base)) {
    if (is.null(y) || !is.null(z)) {
      stop("When using `lines3d()` in a pipe, supply the line points as a single 3-column matrix via the next argument.", call. = FALSE)
    }
    x <- y
    y <- NULL
  }
  points <- xyz_matrix(x, y, z)
  if (nrow(points) < 2L) {
    stop("`lines3d()` requires at least two points.", call. = FALSE)
  }

  lines <- structure(
    list(
      type = "lines3d",
      points = unname(points),
      color = normalize_babylon_color(color),
      alpha = alpha,
      width = normalize_element_size(width, "width"),
      size_mode = size_mode
    ),
    class = c("babylon_lines", "list")
  )

  append_scene_objects(list(lines), add = add, axes = axes, nticks = nticks, base = base)
}

#' Render lightweight projected 3D text labels
#'
#' @param texts Character vector of labels.
#' @param x,y,z Label coordinates.
#' @param color Label color.
#' @param cex Relative text size multiplier.
#' @param add Whether to add the object to the current Babylonian scene. Use
#'   `add = FALSE` to start a fresh scene.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#'
#' @export
text3d <- function(
  x,
  y = NULL,
  z = NULL,
  texts,
  color = "black",
  cex = 1,
  add = TRUE,
  axes = TRUE,
  nticks = 5
) {
  base <- resolve_scene_base(x)
  if (!is.null(base)) {
    if (is.null(y) || !is.null(z)) {
      stop("When using `text3d()` in a pipe, supply the label points as a single 3-column matrix via the next argument.", call. = FALSE)
    }
    x <- y
    y <- NULL
  }
  points <- xyz_matrix(x, y, z)
  texts <- as.character(texts)

  if (length(texts) == 1L && nrow(points) > 1L) {
    texts <- rep(texts, nrow(points))
  }
  if (length(texts) != nrow(points)) {
    stop("`text3d()` requires one label per point.", call. = FALSE)
  }

  labels <- structure(
    list(
      type = "text3d",
      points = unname(points),
      texts = unname(texts),
      color = normalize_babylon_color(color),
      cex = as.numeric(cex[[1]])
    ),
    class = c("babylon_text", "list")
  )

  append_scene_objects(list(labels), add = add, axes = axes, nticks = nticks, base = base)
}

#' Add rgl-style scene titles and axis labels
#'
#' @param main Optional main title.
#' @param sub Optional subtitle.
#' @param xlab,ylab,zlab Optional axis-label overrides.
#' @param color Title and label color.
#' @param cex Relative title size multiplier.
#' @param add Whether to add the title settings to the current scene. Use
#'   `add = FALSE` to start a fresh empty scene carrying only the title.
#'
#' @export
title3d <- function(x = NULL, main = NULL, sub = NULL, xlab = NULL, ylab = NULL, zlab = NULL, color = "black", cex = 1, add = TRUE) {
  base <- resolve_scene_base(x)
  if (is.null(base) && !is.null(x) && is.null(main)) {
    main <- x
  }

  scene_spec <- resolve_scene_spec(add = add, axes = TRUE, nticks = 5, base = base)
  scene_spec$scene$title <- normalize_scene_title(list(
    main = main,
    sub = sub,
    xlab = xlab,
    ylab = ylab,
    zlab = zlab,
    color = color,
    cex = cex
  ))

  render_scene_spec(scene_spec, base = base)
}

#' Add a 2D scale bar overlay to the current scene
#'
#' @param length Scale bar length in scene units.
#' @param units Optional unit label such as `"mm"`, `"cm"`,
#'   `"procrustes distance"`, or `"other"`.
#' @param custom_units Optional custom unit label used when `units = "other"`.
#' @param label Optional explicit scale bar label. When omitted, Babylonian
#'   builds a label from `length` and the unit text.
#' @param position Corner keyword (`"topleft"`, `"topright"`, `"bottomleft"`,
#'   `"bottomright"`) or a numeric vector of length 2 giving the top-left
#'   insertion point in screen pixels.
#' @param add Whether to add the scale bar to the current scene. Use
#'   `add = FALSE` to start a fresh empty scene carrying only the scale bar.
#'
#' @export
scaleBar3d <- function(x = NULL, length = NULL, units = NULL, custom_units = NULL, label = NULL, position = "bottomright", add = TRUE) {
  base <- resolve_scene_base(x)
  if (is.null(base) && is.null(length) && !is.null(x)) {
    length <- x
  }

  scene_spec <- resolve_scene_spec(add = add, axes = TRUE, nticks = 5, base = base)
  scene_spec$scene$scale_bar <- normalize_scene_scale_bar(list(
    enabled = TRUE,
    length = length,
    units = units,
    custom_units = custom_units,
    label = label,
    position = position
  ))

  render_scene_spec(scene_spec, base = base)
}

#' Render one or more clipping-style planes
#'
#' Planes are specified by coefficients `(a, b, c, d)` for equations of the
#' form `a*x + b*y + c*z + d = 0`.
#'
#' @param a,b,c,d Plane coefficients for equations of the form
#'   `a*x + b*y + c*z + d = 0`. Coefficients are parsed using
#'   [graphics::xyz.coords()] semantics and recycled as needed, which matches
#'   `rgl::planes3d()`. Babylonian also accepts a `3 x 3` point matrix in `a`
#'   to fit a single plane.
#' @param ... Reserved for future material-style arguments.
#' @param color Plane color.
#' @param alpha Plane opacity.
#' @param size Plane sheet size in world units. If `NULL`, Babylonian uses a
#'   scene-relative fallback.
#' @param add Whether to add the object to the current Babylonian scene. Use
#'   `add = FALSE` to start a fresh scene.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#'
#' @export
planes3d <- function(a, b = NULL, c = NULL, d = 0, ..., color = "gray70", alpha = 0.4, size = NULL, add = TRUE, axes = TRUE, nticks = 5) {
  base <- resolve_scene_base(a)
  if (!is.null(base)) {
    if (is.null(b) || !is.null(c)) {
      stop("When using `planes3d()` in a pipe, supply the plane coefficients or point matrix via the next argument.", call. = FALSE)
    }
    a <- b
    b <- NULL
  }
  coeffs <- plane_coefficients(a, b = b, c = c, d = d)
  planes <- list(
    type = "planes3d",
    coefficients = unname(coeffs),
    color = normalize_babylon_color(color),
    alpha = alpha,
    size = if (is.null(size)) NULL else as.numeric(size[[1]])
  )

  append_scene_objects(list(planes), add = add, axes = axes, nticks = nticks, base = base)
}

#' Shade a 3D surface or mesh
#'
#' This mirrors the feel of `rgl::shade3d()` by adding a shaded surface object
#' to the current scene by default.
#'
#' @param x A `mesh3d`, `babylon_mesh`, compatible Babylonian mesh object, or a
#'   Babylonian htmlwidget / `babylon_scene` when using `shade3d()` in a pipe.
#' @param mesh Optional mesh to add when `x` is an existing Babylonian
#'   htmlwidget or `babylon_scene`, for example `plot3d(base) |> shade3d(mesh)`.
#' @param color Optional surface color.
#' @param alpha Optional surface opacity.
#' @param specularity Optional surface specularity.
#' @param add Whether to add the object to the current Babylonian scene. Use
#'   `add = FALSE` to start a fresh scene.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#' @param ... Additional mesh graphical parameters.
#'
#' @export
shade3d <- function(
  x,
  mesh = NULL,
  color = NULL,
  alpha = NULL,
  specularity = "black",
  add = TRUE,
  axes = TRUE,
  nticks = 5,
  ...
) {
  base <- NULL
  target <- x

  if (inherits(x, "htmlwidget") || inherits(x, "babylon_scene")) {
    if (is.null(mesh)) {
      stop("When `x` is a Babylonian htmlwidget or `babylon_scene`, supply the mesh to add via `mesh`.", call. = FALSE)
    }
    base <- x
    target <- mesh
  }

  if (inherits(target, "mesh3d")) {
    mesh <- do.call(
      as_babylon_mesh,
      c(list(x = target, color = color, alpha = alpha, specularity = specularity), list(...))
    )
    return(append_scene_objects(list(mesh), add = add, axes = axes, nticks = nticks, base = base))
  }

  if (inherits(target, "babylon_mesh")) {
    args <- c(list(...), list(color = color, alpha = alpha, specularity = specularity))
    args <- args[!vapply(args, is.null, logical(1))]
    target <- do.call(modify_babylon_mesh, c(list(x = target, args = args)))
    return(append_scene_objects(list(target), add = add, axes = axes, nticks = nticks, base = base))
  }

  if (is.list(target) && identical(target$type, "mesh3d")) {
    mesh <- normalize_scene_object(target)
    mesh <- modify_babylon_mesh(
      mesh,
      c(
        list(...),
        list(color = color, alpha = alpha, specularity = specularity)
      )
    )
    return(append_scene_objects(list(mesh), add = add, axes = axes, nticks = nticks, base = base))
  }

  stop(
    "`shade3d()` currently supports `mesh3d` and `babylon_mesh` objects, or a Babylonian htmlwidget / `babylon_scene` followed by one of those mesh types.",
    call. = FALSE
  )
}

#' Render a 3D mesh as a wireframe
#'
#' This mirrors the feel of `rgl::wire3d()`/`wireframe`-style plotting by
#' rendering mesh edges using Babylon's wireframe material mode.
#'
#' @param x A `mesh3d`, `babylon_mesh`, compatible Babylonian mesh object, or a
#'   Babylonian htmlwidget / `babylon_scene` when using `wireframe3d()` in a pipe.
#' @param mesh Optional mesh to add when `x` is an existing Babylonian
#'   htmlwidget or `babylon_scene`, for example `plot3d(base) |> wireframe3d(mesh)`.
#' @param color Optional wireframe color.
#' @param alpha Optional wireframe opacity.
#' @param specularity Optional surface specularity.
#' @param add Whether to add the object to the current Babylonian scene. Use
#'   `add = FALSE` to start a fresh scene.
#' @param axes Whether to draw lightweight scene axes, ticks, labels, and a
#'   bounding box.
#' @param nticks Approximate number of tick marks per axis when `axes = TRUE`.
#' @param ... Additional mesh graphical parameters.
#'
#' @export
wireframe3d <- function(
  x,
  mesh = NULL,
  color = NULL,
  alpha = NULL,
  specularity = "black",
  add = TRUE,
  axes = TRUE,
  nticks = 5,
  ...
) {
  base <- NULL
  target <- x

  if (is_scene_container(x)) {
    if (is.null(mesh)) {
      stop("When `x` is a Babylonian htmlwidget or `babylon_scene`, supply the mesh to add via `mesh`.", call. = FALSE)
    }
    base <- x
    target <- mesh
  }

  if (inherits(target, "mesh3d")) {
    mesh <- do.call(
      as_babylon_mesh,
      c(list(x = target, color = color, alpha = alpha, specularity = specularity), list(...))
    )
    return(append_scene_objects(
      list(modify_babylon_mesh(mesh, list(wireframe = TRUE))),
      add = add,
      axes = axes,
      nticks = nticks,
      base = base
    ))
  }

  if (inherits(target, "babylon_mesh")) {
    args <- c(list(...), list(color = color, alpha = alpha, specularity = specularity, wireframe = TRUE))
    args <- args[!vapply(args, is.null, logical(1))]
    target <- do.call(modify_babylon_mesh, c(list(x = target, args = args)))
    return(append_scene_objects(list(target), add = add, axes = axes, nticks = nticks, base = base))
  }

  if (is.list(target) && identical(target$type, "mesh3d")) {
    mesh <- normalize_scene_object(target)
    mesh <- modify_babylon_mesh(
      mesh,
      c(
        list(...),
        list(color = color, alpha = alpha, specularity = specularity, wireframe = TRUE)
      )
    )
    return(append_scene_objects(list(mesh), add = add, axes = axes, nticks = nticks, base = base))
  }

  stop(
    "`wireframe3d()` currently supports `mesh3d` and `babylon_mesh` objects, or a Babylonian htmlwidget / `babylon_scene` followed by one of those mesh types.",
    call. = FALSE
  )
}

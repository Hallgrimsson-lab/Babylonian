context("Field kit wrappers")

grid_phase <- function(scale, rows = 3, cols = 4) {
  rc <- expand.grid(c = seq_len(cols) - 1, r = seq_len(rows) - 1)
  cbind(scale * cos(2 * pi * rc$c / cols), scale * sin(2 * pi * rc$c / cols), rc$r)
}

decode_f32 <- function(blob) {
  raw <- jsonlite::base64_dec(blob$b64)
  readBin(raw, "double", n = length(raw) / 4, size = 4, endian = "little")
}

decode_u32 <- function(blob) {
  raw <- jsonlite::base64_dec(blob$b64)
  halves <- readBin(raw, "integer", n = length(raw) / 2, size = 2, signed = FALSE, endian = "little")
  halves[c(TRUE, FALSE)] + 65536 * halves[c(FALSE, TRUE)]
}

bands <- list(list(to = -2, color = "#2f6bd8", label = "low"), list(to = 2, color = "#4b5b78"),
              list(to = Inf, color = "#d8312a"))

test_that("blobs round-trip row-major and keep large indices", {
  m <- matrix(c(1, 2, 3, 4, 5, 6), ncol = 3, byrow = TRUE)
  expect_equal(decode_f32(encode_f32(m)), c(1, 2, 3, 4, 5, 6))
  expect_true(is.nan(decode_f32(encode_f32(c(1, NA)))[2]))
  expect_equal(decode_u32(encode_u32(c(0, 70000, 3))), c(0, 70000, 3))
  expect_error(encode_u32(-1))
})

test_that("animated surfaces carry one array per phase and a field material", {
  s <- animated_surface3d(
    list(grid_phase(1), grid_phase(1.2)), name = "wall",
    grid = list(rows = 3, cols = 4, subdivide = 4, cap = TRUE),
    field = list(rep(0, 12), rep(1, 12)),
    material = field_material3d(band_ramp3d(bands, soft = 0.8), limits = c(-8, 8), contours = "band_edges"),
    lines = list(surface_lines3d("outer_grid", color = "#8898b0", alpha = 0.4)),
    views = "structure"
  )
  expect_equal(length(s$positions), 2)
  expect_equal(decode_f32(s$positions[[2]])[1:3], c(1.2, 0, 0), tolerance = 1e-6)
  expect_equal(decode_f32(s$field$values[[2]]), rep(1, 12))
  expect_null(s$material$ramp$bands[[3]]$to)
  json <- jsonlite::fromJSON(htmlwidgets:::toJSON(normalize_scene_object(s)), simplifyVector = FALSE)
  expect_equal(json$views, list("structure"))
  expect_equal(json$material$type, "field")
  expect_equal(json$lines[[1]]$edges, "outer_grid")
})

test_that("validation catches impossible surfaces", {
  expect_error(animated_surface3d(grid_phase(1), name = "x", inner = grid_phase(0.8)))
  expect_error(animated_surface3d(grid_phase(1), name = "x", material = field_material3d(c("#000", "#fff"))))
  expect_error(surface_lines3d("diagonals"))
  expect_error(field_material3d("#000", limits = c(1, 0)))
})

test_that("grid embedding uses bilinear cell weights", {
  e <- grid_embed3d(rbind(c(1.25, 3.5, 0.4), c(2, 0, 1)), rows = 3, cols = 4,
                    layers = list("endo", "epi"), encode = FALSE)
  expect_equal(as.integer(e$index[1:4]), c(7L, 11L, 8L, 4L))
  expect_equal(as.numeric(e$weight[1:4]), c(0.375, 0.125, 0.125, 0.375))
  expect_equal(as.numeric(e$weight[5:8]), c(0, 1, 0, 0))
  expect_equal(as.numeric(e$t), c(0.4, 1))
})

test_that("scene settings build playback, views, presets and render", {
  sc <- fieldkit_scene3d(
    n_phases = 20, marks = list(list(at = 19, label = "ED")),
    views = list(view3d("structure", clock = 19, legend = band_legend3d(bands, title = "z")), view3d("function")),
    layout = c("structure", "function"),
    presets = list(septal = camera_preset3d(c(2, 0, 0), c(0, 0, 1))), preset = "septal",
    background = "#12121e", post_message = TRUE
  )
  expect_equal(sc$playback$n_phases, 20L)
  expect_equal(sc$views[[1]]$clock$phase, 19)
  expect_null(sc$views[[2]]$clock)
  expect_equal(sc$camera$presets$septal$direction, c(1, 0, 0))
  expect_equal(sc$render$tone_mapping, "aces")
  expect_false(sc$axes)
  expect_error(fieldkit_scene3d(presets = list(a = camera_preset3d(c(1, 0, 0), c(0, 1, 0))), preset = "b"))
  expect_error(fieldkit_scene3d(views = list(view3d("a"), view3d("a"))))

  w <- babylon(list(wide_lines3d(rbind(c(0, 0, 0), c(1, 0, 0)), name = "l")), scene = sc)
  expect_equal(w$x$scene$playback$n_phases, 20L)
  expect_equal(w$x$objects[[1]]$type, "wide_lines3d")
  deps <- vapply(htmlwidgets::getDependency("babylon", "Babylonian"), function(d) d$name, character(1))
  expect_true("babylonian-fieldkit" %in% deps)
})

const PAGE_WIDTH = 595.28
const PAGE_HEIGHT = 841.89
const MARGIN = 24

/** Reconstruct the current viewport, followed by every scrollable page section. */
export async function issuePagePdf(root: HTMLElement, filename: string): Promise<File> {
  const [{ default: html2canvas }, { PDFDocument, StandardFonts }] = await Promise.all([
    import('html2canvas'),
    import('pdf-lib'),
  ])
  const width = Math.ceil(Math.max(root.scrollWidth, root.getBoundingClientRect().width))
  const height = Math.ceil(root.scrollHeight)
  if (!width || !height) throw new Error('The ClinicForce page could not be captured.')

  const contentWidth = PAGE_WIDTH - MARGIN * 2
  const contentHeight = PAGE_HEIGHT - MARGIN * 2
  const sliceHeight = Math.max(1, Math.floor((contentHeight / contentWidth) * width))
  const step = Math.max(1, sliceHeight - 40)
  const scale = Math.min(1.5, 1600 / width)
  const pdf = await PDFDocument.create()
  const font = await pdf.embedFont(StandardFonts.Helvetica)

  async function capture(offset: number, segmentHeight: number) {
    const canvas = await html2canvas(root, {
      backgroundColor: '#ffffff',
      scale,
      useCORS: true,
      y: offset,
      width,
      height: segmentHeight,
      windowWidth: Math.max(window.innerWidth, width),
      windowHeight: Math.max(window.innerHeight, Math.min(height, 4000)),
      ignoreElements: (element) => element.classList.contains('prebooking-issue-trigger'),
    })
    if (!canvas.width || !canvas.height) throw new Error('The ClinicForce page capture was empty.')
    const image = await pdf.embedJpg(canvas.toDataURL('image/jpeg', 0.85))
    canvas.width = 0
    canvas.height = 0
    return image
  }

  const rootTop = root.getBoundingClientRect().top + window.scrollY
  const viewportOffset = Math.max(0, Math.min(height - 1, window.scrollY - rootTop))
  const viewportHeight = Math.min(height - viewportOffset, window.innerHeight)
  const viewport = await capture(viewportOffset, viewportHeight)
  const cover = pdf.addPage([PAGE_WIDTH, PAGE_HEIGHT])
  cover.drawText('ClinicForce view at Report issue click', {
    x: MARGIN,
    y: PAGE_HEIGHT - MARGIN - 14,
    size: 13,
    font,
  })
  cover.drawText(new Date().toLocaleString('en-US', { timeZoneName: 'short' }), {
    x: MARGIN,
    y: PAGE_HEIGHT - MARGIN - 32,
    size: 9,
    font,
  })
  const coverScale = Math.min(contentWidth / viewport.width, (contentHeight - 50) / viewport.height)
  const coverHeight = viewport.height * coverScale
  cover.drawImage(viewport, {
    x: MARGIN,
    y: PAGE_HEIGHT - MARGIN - 50 - coverHeight,
    width: viewport.width * coverScale,
    height: coverHeight,
  })

  // Each PDF page gets a separate canvas so long profiles do not hit canvas size limits.
  for (let offset = 0; offset < height; offset += step) {
    const segmentHeight = Math.min(sliceHeight, height - offset)
    const image = await capture(offset, segmentHeight)
    const page = pdf.addPage([PAGE_WIDTH, PAGE_HEIGHT])
    const drawnHeight = (segmentHeight / width) * contentWidth
    page.drawImage(image, {
      x: MARGIN,
      y: PAGE_HEIGHT - MARGIN - drawnHeight,
      width: contentWidth,
      height: drawnHeight,
    })
    if (offset + segmentHeight >= height) break
  }

  return new File([new Uint8Array(await pdf.save())], filename, { type: 'application/pdf' })
}
